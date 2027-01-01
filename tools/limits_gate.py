#!/usr/bin/env python3
"""Offline PR gate for the canonical standing limits (DEC-20991020-083200).

Re-runs the cash / gold / bullion-share / AI floor-ceiling gates from tools/portfolio_context.py
(plus the classification gate below) against the positions snapshots committed in the theses/<run>/ folders a PR touches, and fails
ONLY on a breach the proposal would CAUSE or WORSEN relative to its baseline. A breach that was
already there and is unchanged (or improved) is reported but does not fail the gate.

Fully offline and deterministic: no IBKR connector, no yfinance, no credentials. Every number is
recomputed from the committed rows (ticker, GBP value) + NAV + cash using the cluster map and
limit constants in portfolio_context.py -- the gate strings stored in a snapshot are never
trusted (hand-built post-trade files can carry stale rule blocks copied from the pre-trade book).

Snapshots inside a run folder:
  pre-trade  (the book as pulled)  ibkr_raw.json (rebuilt via portfolio_context.build) or,
                                   failing that, portfolio_context.json
  proposal   (the book after the   portfolio_context_posttrade.json / _post_trade / _proposed /
              proposed trades)     _proforma / _pro_forma .json

Baseline for each proposal, first that exists:
  1. the same proposal file on the base branch (PR edits an already-merged proposal),
  2. the pre-trade snapshot in the same run folder at the PR head,
  3. the newest pre-trade snapshot on the base branch (theses/ folder with the latest
     YYYY-MM-DD prefix not after the run's own date),
  4. none -> every breach counts as new.
A touched run folder with a snapshot but no proposal proposes no trades, so it is reported for
information only (market drift is not caused by a PR); --gate-snapshots gates it against (3).

"Worse" is measured as breach distance: floor - pct or pct - ceiling as a share of NAV (the
bullion gate: 0.65 - bullion share of the gold sleeve; a zero sleeve counts as share 0, matching
portfolio_context). A breach FAILS when its distance exceeds the baseline's by more than
--tolerance (default 0.0001 = 1bp, absorbs per-row GBP rounding).

The classification gate also fails on a held name (positive GBP value) that is in no cluster in
config/taxonomy.json and not in its `unclassified_ok` list (a row whose `broker_asset_class` is
BOND is placed in rates_duration by portfolio_context.cluster_of). It is judged by NAME against the
baseline, not by distance, so market drift never fails a PR: a proposal with no unclassified
names passes; with no baseline every unclassified name is new; a name the baseline did not
already carry is a new breach; the same names (or fewer) are preexisting. Whitelisted names
are listed, never failed.

config/policy.json readings (line count, sub-minimum lines) are attached to every reading as
`policy_advisory` and shown in the report, but are NOT gated: compare() ignores them and a policy
that cannot be read can never fail or crash the gate.

CLI:
    python3 tools/limits_gate.py pr --base origin/main [--head HEAD] [--run theses/X ...]
                                    [--gate-snapshots] [--tolerance 0.0001] [--json out.json]
    python3 tools/limits_gate.py compare <baseline.json> <proposal.json>
    python3 tools/limits_gate.py check <snapshot.json>
Exit: 0 pass, 1 a new/worsened breach (or a tool error), 2 usage.
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import policy  # noqa: E402
import portfolio_context as pc  # noqa: E402
from common import main_guard  # noqa: E402

PRE_TRADE_FILES = ("ibkr_raw.json", "portfolio_context.json")
PROPOSAL_FILES = ("portfolio_context_posttrade.json", "portfolio_context_post_trade.json",
                  "portfolio_context_proposed.json", "portfolio_context_proforma.json",
                  "portfolio_context_pro_forma.json")
DEFAULT_TOLERANCE = 1e-4
RUN_RE = re.compile(r"^theses/([A-Za-z0-9._-]+)/")
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

GATES = ("cash_floor", "cash_ceiling", "gold_floor", "gold_ceiling", "gold_bullion",
         "ai_floor", "ai_ceiling", "classification")


# --- snapshot -> holdings ------------------------------------------------------------------

def _ticker(t):
    return str(t).split(" @")[0].strip()


def holdings_from_snapshot(obj, name="snapshot"):
    """Normalise a parsed ibkr_raw.json or portfolio_context*.json to
    {"nav", "cash", "rows": [{"ticker", "gbp", "broker_asset_class"}]}."""
    if "summary" in obj and "positions" in obj and "balances" in obj:   # raw IBKR pull
        ctx = pc.build(obj)
        return {"nav": float(ctx["nav"]), "cash": float(ctx["cash"]),
                "rows": [{"ticker": r["ticker"], "gbp": float(r["gbp"]),
                          "broker_asset_class": r["broker_asset_class"]} for r in ctx["rows"]],
                "kind": "ibkr_raw"}
    rows = obj.get("rows") or obj.get("positions")
    if rows is None or "nav" not in obj or "cash" not in obj:
        raise ValueError(f"{name}: not a positions snapshot (need nav, cash and rows/positions)")
    return {"nav": float(obj["nav"]), "cash": float(obj["cash"]),
            "rows": [{"ticker": _ticker(r["ticker"]), "gbp": float(r["gbp"]),
                      "broker_asset_class": r.get("broker_asset_class")} for r in rows],
            "kind": "portfolio_context"}


# --- the gates (same constants + band_rule as portfolio_context.build) --------------------

def _policy_advisory(h):
    """Line-count and minimum-size readings against config/policy.json. Advisory only: any failure
    to load or read the policy is returned as an `error`, never raised."""
    try:
        pol = policy.load_policy()
        return {**policy.book_readings(h["rows"], h["nav"], pol),
                "file": policy.FILE_LABEL, "sha": pol.get("sha")}
    except Exception as exc:   # noqa: BLE001 -- advisory must never break the gate
        return {"file": policy.FILE_LABEL, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}


def evaluate(h):
    """Recompute the canonical limit readings for a holdings dict."""
    nav, cash = h["nav"], h["cash"]
    if not nav or nav <= 0:
        raise ValueError("snapshot NAV must be positive")
    ai_gbp = sum(r["gbp"] for r in h["rows"] if pc.CLUSTER.get(r["ticker"]) == pc.AI_KEY)
    gold_gbp = sum(r["gbp"] for r in h["rows"] if pc.CLUSTER.get(r["ticker"]) == "gold")
    bullion_gbp = sum(r["gbp"] for r in h["rows"] if r["ticker"] in pc.BULLION)
    cash_r = pc.band_rule(cash, nav, pc.CASH_LIMITS["floor"], pc.CASH_LIMITS["ceiling"])
    gold_r = pc.band_rule(gold_gbp, nav, pc.CLUSTER_FLOORS["gold_sleeve"], pc.CLUSTER_CAPS["gold_sleeve"])
    ai_r = pc.band_rule(ai_gbp, nav, pc.CLUSTER_FLOORS[pc.AI_KEY], pc.CLUSTER_CAPS[pc.AI_KEY])
    share = bullion_gbp / gold_gbp if gold_gbp else None
    sh = share if share is not None else 0.0
    cash_pct, gold_pct, ai_pct = cash / nav, gold_gbp / nav, ai_gbp / nav
    dist = {
        "cash_floor": max(0.0, pc.CASH_LIMITS["floor"] - cash_pct),
        "cash_ceiling": max(0.0, cash_pct - pc.CASH_LIMITS["ceiling"]),
        "gold_floor": max(0.0, pc.CLUSTER_FLOORS["gold_sleeve"] - gold_pct),
        "gold_ceiling": max(0.0, gold_pct - pc.CLUSTER_CAPS["gold_sleeve"]),
        "gold_bullion": max(0.0, pc.GOLD_MIN_BULLION - sh),
        "ai_floor": max(0.0, pc.CLUSTER_FLOORS[pc.AI_KEY] - ai_pct),
        "ai_ceiling": max(0.0, ai_pct - pc.CLUSTER_CAPS[pc.AI_KEY]),
    }
    gate = {
        "cash_floor": cash_r["floor_gate"], "cash_ceiling": cash_r["ceiling_gate"],
        "gold_floor": gold_r["floor_gate"], "gold_ceiling": gold_r["ceiling_gate"],
        "gold_bullion": "PASS" if (share is not None and share >= pc.GOLD_MIN_BULLION) else "BREACH",
        "ai_floor": ai_r["floor_gate"], "ai_ceiling": ai_r["ceiling_gate"],
    }
    unplaced = {r["ticker"] for r in h["rows"] if r["gbp"] > 0
                and pc.cluster_of(r["ticker"], r.get("broker_asset_class")) == "unclassified"}
    unclassified = sorted(unplaced - pc.UNCLASSIFIED_OK)
    whitelisted = sorted(unplaced & pc.UNCLASSIFIED_OK)
    un_pct = sum(r["gbp"] for r in h["rows"] if r["gbp"] > 0 and r["ticker"] in unclassified) / nav
    dist["classification"] = un_pct
    gate["classification"] = "BREACH" if unclassified else "PASS"
    pend = pc.ai_incl_pending(h["rows"], ai_gbp, nav)   # informational only: no gate reads it
    return {"nav": round(nav, 2), "cash_pct": round(cash_pct, 6), "gold_pct": round(gold_pct, 6),
            "bullion_share": round(share, 6) if share is not None else None,
            "ai_pct": round(ai_pct, 6), "gate": gate,
            "ai_pct_incl_pending": pend["ai_cluster_pct_incl_pending"],
            "ai_cap_breached_incl_pending": pend["ai_cap_breached_incl_pending"],
            "ai_pending_names": pend["ai_pending_names"], "pending_note": pend["pending_note"],
            "classification": {"unclassified": unclassified, "whitelisted": whitelisted,
                               "unclassified_pct": round(un_pct, 6)},
            "policy_advisory": _policy_advisory(h),
            "distance": {k: round(v, 6) for k, v in dist.items()}}


def _compare_classification(baseline, proposal):
    """Judge the classification gate by NAMES: market drift in an unclassified name's weight must
    not fail a PR; only introducing a name the baseline did not carry does."""
    names = list((proposal.get("classification") or {}).get("unclassified") or [])
    base_names = (list((baseline.get("classification") or {}).get("unclassified") or [])
                  if baseline else [])
    new = [n for n in names if n not in base_names] if baseline else list(names)
    if not names:
        status = "pass"
    elif baseline is None or new:
        status = "new_breach"
    else:
        status = "preexisting"
    return {"gate": "classification", "status": status,
            "baseline_distance": baseline["distance"]["classification"] if baseline else None,
            "proposal_distance": proposal["distance"]["classification"],
            "names": names, "new_names": new, "fail": status == "new_breach"}


def compare(baseline, proposal, tolerance=DEFAULT_TOLERANCE):
    """Classify every gate of `proposal` (evaluate() output) against `baseline` (or None).
    status: pass | new_breach | worsened | preexisting (unchanged or improved breach) |
    within_tolerance (a new breach no larger than `tolerance`, i.e. rounding noise)."""
    out = []
    for g in GATES:
        if g == "classification":
            out.append(_compare_classification(baseline, proposal))
            continue
        d1 = proposal["distance"][g]
        d0 = baseline["distance"][g] if baseline else 0.0
        if proposal["gate"][g] == "PASS" or d1 <= 0:
            status = "pass"
        elif baseline is None:
            status = "new_breach"
        elif d0 <= 0:
            status = "new_breach" if d1 > tolerance else "within_tolerance"
        elif d1 > d0 + tolerance:
            status = "worsened"
        else:
            status = "preexisting"
        out.append({"gate": g, "status": status, "baseline_distance": d0 if baseline else None,
                    "proposal_distance": d1, "fail": status in ("new_breach", "worsened")})
    return out


# --- git plumbing ---------------------------------------------------------------------------

def _git(*args, check=True):
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:200]}")
    return r


class BadSnapshot(ValueError):
    """A snapshot file exists at the revision but is not parseable JSON."""


def parse_json_bytes(raw, label="snapshot"):
    """JSON from raw bytes, tolerating a UTF-8 BOM (older runs were written by Windows tools)."""
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BadSnapshot(f"{label}: unparseable JSON ({type(exc).__name__}: {str(exc)[:80]})") from exc


def git_show(rev, path):
    """Parsed JSON at rev:path, or None if the path does not exist at rev.
    Raises BadSnapshot when the file exists but cannot be parsed."""
    r = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True)
    if r.returncode != 0:
        return None
    return parse_json_bytes(r.stdout, f"{rev}:{path}")


def _show_or_none(rev, path, notes):
    """git_show that records an unparseable file in `notes` instead of raising."""
    try:
        return git_show(rev, path)
    except BadSnapshot as exc:
        notes.append(str(exc))
        return None


def git_ls_runs(rev):
    r = _git("ls-tree", "-d", "--name-only", f"{rev}:theses", check=False)
    return [x for x in r.stdout.splitlines() if x] if r.returncode == 0 else []


def touched_runs(base, head):
    names = _git("diff", "--name-only", f"{base}...{head}", "--", "theses/").stdout.splitlines()
    return sorted({m.group(1) for n in names if (m := RUN_RE.match(n))})


def load_pre_trade(rev, run):
    """(holdings, path) for the pre-trade book of theses/<run> at rev, or (None, None)."""
    for f in PRE_TRADE_FILES:
        path = f"theses/{run}/{f}"
        try:
            obj = git_show(rev, path)
        except BadSnapshot:
            continue   # unparseable file -> try the next candidate
        if obj is None:
            continue
        try:
            return holdings_from_snapshot(obj, path), path
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue   # schema drift in an old pull -> try the next file
    return None, None


def latest_base_book(base, before_date=None, exclude=None):
    def key(run):
        m = DATE_RE.match(run)
        return (m.group(1) if m else "", run)
    for run in sorted(git_ls_runs(base), key=key, reverse=True):
        d = key(run)[0]
        if not d or run == exclude or (before_date and d > before_date):
            continue
        h, path = load_pre_trade(base, run)
        if h is not None:
            return h, path
    return None, None


def _error_entry(run, notes):
    """A run whose snapshot could not be read: reported, never gated, never a crash."""
    return {"run": run, "proposal": None, "mode": "unreadable", "baseline": None,
            "baseline_kind": "none", "readings": None, "gates": [], "errors": notes}


def gate_pr(base, head="HEAD", runs=None, gate_snapshots=False, tolerance=DEFAULT_TOLERANCE):
    runs = runs if runs is not None else touched_runs(base, head)
    results = []
    for run in runs:
        run = run.strip("/").split("/")[-1]
        m = DATE_RE.match(run)
        run_date = m.group(1) if m else None
        notes = []
        proposals = [f"theses/{run}/{f}" for f in PROPOSAL_FILES
                     if _show_or_none(head, f"theses/{run}/{f}", notes) is not None]
        pre, pre_path = load_pre_trade(head, run)
        if not proposals and pre is None:
            if notes:
                results.append(_error_entry(run, notes))
            continue
        stale = None
        for f in ("portfolio_context.json", "ibkr_raw.json"):   # context first: it carries `snapshot`
            stale = stale or snapshot_staleness(_show_or_none(head, f"theses/{run}/{f}", notes), run)
        if notes:   # an unreadable sibling file must be visible, not silently dropped
            stale = "; ".join(x for x in (stale, "unreadable file(s) ignored: " + " | ".join(notes)) if x)
        if not proposals:
            entry = {"run": run, "proposal": pre_path, "mode": "snapshot_only", "stale_note": stale}
            base_h, base_path = (latest_base_book(base, run_date, exclude=run) if gate_snapshots
                                 else (None, None))
            ev = evaluate(pre)
            entry["readings"] = ev
            entry["baseline"] = base_path
            entry["baseline_kind"] = "latest_base_book" if base_h else "none"
            entry["gates"] = compare(evaluate(base_h) if base_h else None, ev, tolerance)
            if not gate_snapshots or base_h is None:
                for g in entry["gates"]:
                    g["fail"] = False
                    if g["status"] != "pass":
                        g["status"] = "informational"
            results.append(entry)
            continue
        for p in proposals:
            try:
                prop = holdings_from_snapshot(git_show(head, p), p)
                base_obj = git_show(base, p)
            except (BadSnapshot, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
                results.append(_error_entry(run, [f"{p}: {type(exc).__name__}: {str(exc)[:120]}"]))
                continue
            if base_obj is not None:
                bh, bpath, how = holdings_from_snapshot(base_obj, p), f"{base}:{p}", "base_proposal"
            elif pre is not None:
                bh, bpath, how = pre, pre_path, "pre_trade_same_run"
            else:
                bh, bpath = latest_base_book(base, run_date, exclude=run)
                how = "latest_base_book" if bh else "none"
            ev = evaluate(prop)
            results.append({"run": run, "proposal": p, "mode": "proposal", "baseline": bpath, "stale_note": stale,
                            "baseline_kind": how, "readings": ev,
                            "baseline_readings": evaluate(bh) if bh else None,
                            "gates": compare(evaluate(bh) if bh else None, ev, tolerance)})
    return results


# --- reporting ------------------------------------------------------------------------------

def _pct(x):
    return "n/a" if x is None else f"{100 * x:.2f}%"


def snapshot_staleness(obj, run):
    """Note when a snapshot is older than the run it sits in (a copied pull). Informational:
    the gate still compares baseline and proposal, but the reader must know the book is stale."""
    if not isinstance(obj, dict):
        return None
    snap = obj.get("snapshot") or {}
    m = DATE_RE.match(run)
    as_of = str(obj.get("as_of") or snap.get("taken") or "")[:10]
    notes = []
    if str(snap.get("source", "")).startswith("copied_from:"):
        notes.append(f"book snapshot {snap['source'].replace('copied_from:', 'copied from ')}")
    if m and DATE_RE.match(as_of):
        import datetime
        age = (datetime.date.fromisoformat(m.group(1)) - datetime.date.fromisoformat(as_of)).days
        if age > 1:
            notes.append(f"book snapshot dated {as_of} is {age} days older than the run")
    return "; ".join(notes) or None


def _classification_lines(ev, gates):
    """Unclassified (gated) and whitelisted held names, one line each; nothing when there are none."""
    cl = ev.get("classification") or {}
    out = []
    if cl.get("unclassified"):
        new = next((g.get("new_names") for g in gates if g["gate"] == "classification"), None)
        out.append(f"Unclassified held names (in no cluster, not whitelisted): {', '.join(cl['unclassified'])} "
                   f"({_pct(cl.get('unclassified_pct'))} of NAV)"
                   + (f"; new vs baseline: {', '.join(new)}" if new else "")
                   + ". Place each in config/taxonomy.json or whitelist it.")
    if cl.get("whitelisted"):
        out.append(f"Whitelisted unclassified (unclassified_ok): {', '.join(cl['whitelisted'])}.")
    return [x for line in out for x in (line, "")]


def _advisory_lines(ev):
    """Short policy readout; informational, never gated."""
    adv = ev.get("policy_advisory")
    if not adv:
        return []
    if adv.get("error"):
        return [f"Advisory ({adv.get('file', 'config/policy.json')}, not gated): unavailable ({adv['error']}).", ""]
    ln, sub = adv.get("lines") or {}, adv.get("sub_minimum") or {}
    names = ", ".join(n["ticker"] for n in sub.get("names") or [])
    return [f"Advisory ({adv.get('file', 'config/policy.json')}, not gated): {ln.get('value')} lines vs maximum "
            f"{ln.get('max')} ({ln.get('gate')}); {sub.get('count', 0)} line(s) below the "
            f"{sub.get('min_pct_nav')}% minimum" + (f": {names}" if names else "") + ".", ""]


def render_markdown(results):
    if not results:
        return "### Limits gate\n\nNo positions snapshot or proposal in the touched theses/ folders. Nothing to gate.\n"
    failed = any(g["fail"] for r in results for g in r["gates"])
    lines = [f"### Limits gate: {'FAIL' if failed else 'PASS'}", "",
             f"Canonical limits per {pc.LIMITS_SOURCE}: cash 5-30% NAV, gold 5-15% NAV with "
             "bullion >=65% of the sleeve, AI 10-50% NAV.", ""]
    for r in results:
        if r.get("mode") == "unreadable":
            lines += [f"**{r['run']}**: snapshot unreadable, NOT gated: " + "; ".join(r["errors"]), ""]
            continue
        ev = r["readings"]
        what = r["mode"]
        if what == "snapshot_only":
            what = "snapshot only, gated" if r.get("baseline_kind") == "latest_base_book" else "snapshot only, informational"
        if r.get("stale_note"):
            lines += [f"> ⚠ STALE: {r['stale_note']}. Re-pull positions before acting on a size.", ""]
        lines += [f"**{r['run']}**: `{r['proposal']}` ({what}); baseline: "
                  f"`{r.get('baseline') or 'none'}` ({r.get('baseline_kind', 'n/a')})", "",
                  f"cash {_pct(ev['cash_pct'])} · gold {_pct(ev['gold_pct'])} (bullion "
                  f"{_pct(ev['bullion_share'])} of sleeve) · AI {_pct(ev['ai_pct'])}", "",
                  ]
        if ev.get("ai_pending_names"):
            lines += [f"Info only (not gated): AI {_pct(ev['ai_pct_incl_pending'])} of NAV if pending "
                      f"{', '.join(ev['ai_pending_names'])} were counted "
                      f"({'above' if ev['ai_cap_breached_incl_pending'] else 'within'} the "
                      f"{100 * pc.CLUSTER_CAPS[pc.AI_KEY]:g}% ceiling)."
                      + (f" {ev['pending_note']}." if ev.get("pending_note") else ""), ""]
        lines += ["| gate | status | baseline breach | proposal breach |", "|---|---|---|---|"]
        for g in r["gates"]:
            lines.append(f"| {g['gate']} | {g['status']}{' ❌' if g['fail'] else ''} | "
                         f"{_pct(g['baseline_distance'])} | {_pct(g['proposal_distance'])} |")
        lines.append("")
        lines += _classification_lines(ev, r["gates"])
        lines += _advisory_lines(ev)
    return "\n".join(lines) + "\n"


def load_json_file(path):
    with open(path, "rb") as f:
        return parse_json_bytes(f.read(), path)


def _utf8_streams():
    """The markdown report carries non-ASCII glyphs; emit UTF-8 whatever the console code page is
    (a cp1252 Windows console otherwise raises UnicodeEncodeError mid-report)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def main():
    _utf8_streams()
    ap = argparse.ArgumentParser(description="Offline canonical-limits gate (see module docstring).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pr", help="gate the theses/ run folders changed between base and head")
    p.add_argument("--base", required=True, help="base revision, e.g. origin/main")
    p.add_argument("--head", default="HEAD")
    p.add_argument("--run", action="append", default=None, help="run folder (repeatable); default: from the diff")
    p.add_argument("--gate-snapshots", action="store_true",
                   help="also gate snapshot-only runs against the newest base-branch book")
    p.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE)
    p.add_argument("--json", default=None, help="write the full result JSON here")
    c = sub.add_parser("compare", help="gate a proposal snapshot file against a baseline file")
    c.add_argument("baseline")
    c.add_argument("proposal")
    c.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE)
    k = sub.add_parser("check", help="print the limit readings for one snapshot file")
    k.add_argument("snapshot")
    a = ap.parse_args()

    if a.cmd == "check":
        print(json.dumps(evaluate(holdings_from_snapshot(load_json_file(a.snapshot), a.snapshot)), indent=1))
        return
    if a.cmd == "compare":
        b = evaluate(holdings_from_snapshot(load_json_file(a.baseline), a.baseline))
        ev = evaluate(holdings_from_snapshot(load_json_file(a.proposal), a.proposal))
        results = [{"run": "-", "proposal": a.proposal, "mode": "proposal", "baseline": a.baseline,
                    "baseline_kind": "file", "readings": ev, "baseline_readings": b,
                    "gates": compare(b, ev, a.tolerance)}]
    else:
        results = gate_pr(a.base, a.head, a.run, a.gate_snapshots, a.tolerance)
        if a.json:
            with open(a.json, "w") as f:
                json.dump(results, f, indent=1)
    md = render_markdown(results)
    print(md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(md)
    sys.exit(1 if any(g["fail"] for r in results for g in r["gates"]) else 0)


if __name__ == "__main__":
    main_guard(main)
