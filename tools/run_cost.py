"""What a committee run cost: write/merge a `cost` block into <run_dir>/run_manifest.json.

  python run_cost.py <run_dir> --from-trace [overrides...]
  python run_cost.py <run_dir> [--seats N] [--models "sonnet:7,opus:2"] [--wall-min M]
         [--tokens T] [--subagent-tokens T] [--web-searches N] [--show]

--from-trace (the default way since the run trace exists) reads <run_dir>/trace.jsonl through
tools/run_trace.py, refreshes the manifest's `trace` block, and fills the cost block from it:
seats = committee subagent runs (baseline included), models = seat runs per tier, subagent_tokens =
the sum of each subagent's final context (the figure the Agent tool reports, so it stays comparable
with older hand-typed blocks), subagent_tokens_processed = every request summed with cache reads,
cio_tokens_processed = the main session's when it served this run alone, tokens_total = the two
processed sums, wall_time_min = the main session's span (else the subagents' span), web_searches =
searches + fetches. `source` says "trace". Any flag given explicitly overrides the trace value.

Block: {seats, models: {tier: count}, wall_time_min, tokens_total, subagent_tokens, web_searches,
recorded_utc}. Only the fields given are updated; the rest of the manifest is preserved (it is
re-serialised with indent=2 like tools/run_scaffold.py writes it). If <run_dir>/reports/ exists and
--seats is not given and no seat count is recorded yet, the report files are counted as a default and
`seats_source` says "counted reports/". --show prints the block without writing. No manifest is a
JSON error (exit 1). Advisory bookkeeping only; nothing here touches a broker or a decision.
"""
import argparse
import datetime
import json
import os

from common import jprint, main_guard


def parse_models(text):
    """'sonnet:7,opus:2' -> {'sonnet': 7, 'opus': 2}. Raises ValueError on a malformed entry."""
    out = {}
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        tier, sep, n = part.partition(":")
        if not sep or not tier.strip() or not n.strip().isdigit():
            raise ValueError(f"bad --models entry '{part}' (want tier:count, e.g. sonnet:7,opus:2)")
        out[tier.strip()] = out.get(tier.strip(), 0) + int(n)
    return out


def count_reports(run_dir):
    d = os.path.join(run_dir, "reports")
    if not os.path.isdir(d):
        return None
    return sum(1 for f in os.listdir(d) if os.path.isfile(os.path.join(d, f)) and not f.startswith("."))


def from_trace(trace):
    """Pure: run_manifest `trace` block (tools/run_trace.summarise) -> cost fields."""
    tok = trace.get("subagent_tokens") or {}
    cio = trace.get("cio") or {}
    cio_tok = (cio.get("tokens") or {}).get("processed")
    sub_proc = tok.get("processed")
    out = {
        "seats": trace.get("seat_runs"),
        "models": {k: v for k, v in (trace.get("by_tier") or {}).items() if k != "?"} or None,
        "subagent_tokens": trace.get("subagent_context_tokens"),
        "subagent_tokens_processed": sub_proc,
        "cio_tokens_processed": cio_tok,
        "tokens_total": (sub_proc or 0) + (cio_tok or 0) if sub_proc is not None else None,
        "wall_time_min": cio.get("wall_min") or trace.get("subagent_span_min"),
        "web_searches": (trace.get("web_search") or 0) + (trace.get("web_fetch") or 0),
    }
    return {k: v for k, v in out.items() if v is not None}


def update_cost(manifest, seats=None, models=None, wall_min=None, tokens=None, subagent_tokens=None,
                web_searches=None, counted_seats=None, now=None, extra=None):
    """Pure: -> (manifest with merged `cost` block, block). Only given fields change; `extra` is a
    dict of further fields (the --from-trace values) applied under the explicit ones."""
    cost = dict(manifest.get("cost") or {})
    given = {"seats": seats, "models": models, "wall_time_min": wall_min, "tokens_total": tokens,
             "subagent_tokens": subagent_tokens, "web_searches": web_searches}
    changed = {k: v for k, v in (extra or {}).items() if v is not None}
    changed.update({k: v for k, v in given.items() if v is not None})
    if seats is not None:
        cost["seats_source"] = "--seats"
    elif extra and extra.get("seats") is not None:
        cost["seats_source"] = "trace"
    elif counted_seats is not None and "seats" not in cost:
        changed["seats"] = counted_seats
        cost["seats_source"] = "counted reports/"
    if not changed:
        return manifest, cost
    cost.update(changed)
    cost["recorded_utc"] = (now or datetime.datetime.utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {**manifest, "cost": cost}, cost


def main():
    ap = argparse.ArgumentParser(description="Record what a committee run cost in run_manifest.json")
    ap.add_argument("run_dir")
    ap.add_argument("--seats", type=int, default=None)
    ap.add_argument("--models", default=None, help='tier:count list, e.g. "sonnet:7,opus:2"')
    ap.add_argument("--wall-min", type=float, default=None)
    ap.add_argument("--tokens", type=int, default=None)
    ap.add_argument("--subagent-tokens", type=int, default=None)
    ap.add_argument("--web-searches", type=int, default=None)
    ap.add_argument("--from-trace", action="store_true",
                    help="fill the block from <run_dir>/trace.jsonl (tools/run_trace.py)")
    ap.add_argument("--show", action="store_true", help="print the cost block and write nothing")
    a = ap.parse_args()
    path = os.path.join(a.run_dir, "run_manifest.json")
    if not os.path.isfile(path):
        raise ValueError(f"no run_manifest.json in {a.run_dir}: scaffold the run first (tools/run_scaffold.py)")
    extra = None
    if a.from_trace and not a.show:
        import run_trace
        with open(path, encoding="utf-8") as fh:
            if json.load(fh).get("platform") == "kilo":
                run_trace.harvest_kilo(a.run_dir)
        if not os.path.isfile(os.path.join(a.run_dir, run_trace.TRACE)):
            raise ValueError(f"no {run_trace.TRACE} in {a.run_dir}: run "
                             "`python3 tools/run_trace.py backfill --run <run>` first")
        extra = dict(from_trace(run_trace.write_summary(a.run_dir)), source="trace")
    with open(path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    if a.show:
        jprint({"run_dir": a.run_dir, "cost": manifest.get("cost")})
        return
    models = parse_models(a.models) if a.models is not None else None
    new, cost = update_cost(manifest, a.seats, models, a.wall_min, a.tokens, a.subagent_tokens,
                            a.web_searches, counted_seats=count_reports(a.run_dir), extra=extra)
    if new is not manifest:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(new, fh, indent=2)
            fh.write("\n")
    import models as models_cfg      # `models` is the --models value here
    models_cfg.refresh(a.run_dir)
    jprint({"run_dir": a.run_dir, "written": new is not manifest, "cost": cost})


if __name__ == "__main__":
    main_guard(main)
