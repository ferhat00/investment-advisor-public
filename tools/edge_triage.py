#!/usr/bin/env python3
"""Edge triage: one cheap line before a full committee run (ORCHESTRATOR.md step 1b).

The CIO writes the variant perception (what the committee would believe that the price does not),
the base rate for the question and the Edge tag, then routes: any edge goes to the full run;
`Edge: none` goes to a quick run or a PASS. The base rate is passed to every voting seat's
round-1 prompt (tools/spawn.py) so a seat starts from it and says why it moves away.

  tools/py tools/edge_triage.py write <run_dir> --variant "<one line>" --base-rate 0.46 \\
      --base-rate-source "<reference class>" --edge informational|analytical|behavioural|structural|none \\
      [--route quick|pass]      # required with --edge none; refused otherwise
  tools/py tools/edge_triage.py read <run_dir>

Writes <run_dir>/edge_triage.json and <run_dir>/EDGE_TRIAGE.md. Both stay out of round 1: the variant
perception is the CIO's view, and a seat sees only the base rate, inside its spawn prompt.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402
from decision_scoring import EDGE_TYPES  # noqa: E402

JSON_NAME, MD_NAME = "edge_triage.json", "EDGE_TRIAGE.md"
ROUTES = ("full", "quick", "pass")


def validate(variant, base_rate, base_rate_source, edge, route):
    """Return the normalised record or raise ValueError."""
    variant = " ".join((variant or "").split())
    if not variant:
        raise ValueError("--variant is required: one line on what the committee would believe that the price does not")
    if len(variant) > 240:
        raise ValueError("--variant must be one short line (at most 240 characters)")
    if isinstance(base_rate, bool) or not isinstance(base_rate, (int, float)) or not 0.0 < base_rate < 1.0:
        raise ValueError("--base-rate must be a probability strictly between 0 and 1")
    source = " ".join((base_rate_source or "").split())
    if not source:
        raise ValueError("--base-rate-source is required: name the reference class the base rate comes from")
    edge = (edge or "").strip().lower()
    if edge == "behavioral":
        edge = "behavioural"
    if edge not in EDGE_TYPES:
        raise ValueError(f"--edge must be one of {' | '.join(EDGE_TYPES)}")
    if edge == "none":
        if route not in ("quick", "pass"):
            raise ValueError("Edge: none routes to a quick run or a PASS: pass --route quick|pass")
    elif route not in (None, "full"):
        raise ValueError(f"Edge: {edge} goes to the full run; --route {route} is only for Edge: none")
    else:
        route = "full"
    return {"variant": variant, "base_rate": round(float(base_rate), 4), "base_rate_source": source,
            "edge": edge, "route": route}


def render_line(rec):
    return (f"Edge: {rec['edge']} | Variant: {rec['variant']} | Base rate: {rec['base_rate']:.2f} "
            f"({rec['base_rate_source']}) | Route: {rec['route']}")


def write(run_dir, **kw):
    rec = validate(**kw)
    rec["written_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(os.path.join(run_dir, JSON_NAME), "w", encoding="utf-8") as fh:
        json.dump(rec, fh, indent=2)
        fh.write("\n")
    with open(os.path.join(run_dir, MD_NAME), "w", encoding="utf-8") as fh:
        fh.write(render_line(rec) + "\n")
    return rec


def read(run_dir):
    """The triage record, or None when the run has none or it does not parse (never an error)."""
    try:
        with open(os.path.join(run_dir, JSON_NAME), encoding="utf-8") as fh:
            rec = json.load(fh)
        return validate(rec.get("variant"), rec.get("base_rate"), rec.get("base_rate_source"),
                        rec.get("edge"), rec.get("route")) | {"written_utc": rec.get("written_utc")}
    except (OSError, ValueError, AttributeError):
        return None


def seat_base_rate_line(rec):
    """The sentence a round-1 voting seat gets; carries the base rate only, never the variant."""
    return (f"Base rate for this question: {rec['base_rate']:.2f} ({rec['base_rate_source']}). "
            "Start `p_thesis` there. Your report says in one or two sentences why you move away from it, "
            "which evidence moves it and by how much; a `p_thesis` within 0.05 of the base rate says "
            "what the evidence is that it does not move you further.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("write")
    w.add_argument("run_dir")
    w.add_argument("--variant", required=True)
    w.add_argument("--base-rate", type=float, required=True, dest="base_rate")
    w.add_argument("--base-rate-source", required=True, dest="base_rate_source")
    w.add_argument("--edge", required=True)
    w.add_argument("--route")
    r = sub.add_parser("read")
    r.add_argument("run_dir")
    a = ap.parse_args()
    if a.cmd == "write":
        jprint(write(a.run_dir, variant=a.variant, base_rate=a.base_rate,
                     base_rate_source=a.base_rate_source, edge=a.edge, route=a.route))
    else:
        jprint(read(a.run_dir) or {"error": f"no valid {JSON_NAME} in {a.run_dir}"})


if __name__ == "__main__":
    main_guard(main)
