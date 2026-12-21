"""Live data-source probe for the weekly network smoke (.github/workflows/live-smoke.yml).

tests/smoke_cli.py (without --offline) covers yfinance via technicals.py NVDA and
decision_scoring. The tools below hit the OTHER feeds (FRED/macro, cross-asset, FX, SEC
EDGAR, BoE, ONS, ECB, EIA, FCA) and are built to DEGRADE rather than fail (common.safe -> "n/a"/null), so a dead feed
exits 0. This probe turns silent degradation into a failure: each command must exit 0, print
JSON, and keep at least MIN_LIVE_SHARE of its leaf values populated.

Network required; never run in the offline CI job.
Run: python tests/live_probe.py   (exit 0 = all feeds alive; one line per probe)
"""
import json
import os
import subprocess
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TOOLS = os.path.join(ROOT, "tools")
MIN_LIVE_SHARE = 0.5

PROBES = [
    ("yfinance  technicals NVDA", ["technicals.py", "NVDA"]),
    ("macro     dashboard", ["macro_data.py", "dashboard"]),
    ("cross     trend", ["cross_asset.py", "trend"]),
    ("fx        carry", ["fx_data.py", "carry"]),
    ("sec-edgar flags AAPL", ["edgar_filings.py", "flags", "AAPL"]),
    ("boe       pack", ["boe_data.py", "pack"]),
    ("ons       pack", ["ons_data.py", "pack"]),
    ("ecb       pack", ["ecb_data.py", "pack"]),
    ("eia       inventory crude", ["eia_data.py", "inventory", "crude"]),
    ("fca       lookup GSK.L", ["fca_shorts.py", "lookup", "GSK.L"]),
]


def leaves(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from leaves(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from leaves(v)
    else:
        yield obj


def degraded(v):
    return v is None or (isinstance(v, str) and v.strip().lower().startswith("n/a"))


def probe(args, timeout=300):
    try:
        r = subprocess.run([sys.executable] + args, cwd=TOOLS, capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"timeout after {timeout}s"
    if r.returncode != 0:
        return False, f"exit={r.returncode} {r.stderr.strip()[-160:]}"
    try:
        out = json.loads(r.stdout)
    except ValueError:
        return False, "stdout is not JSON"
    vals = list(leaves(out))
    if not vals:
        return False, "empty JSON"
    live = sum(not degraded(v) for v in vals) / len(vals)
    return live >= MIN_LIVE_SHARE, f"{100 * live:.0f}% of {len(vals)} fields populated"


if __name__ == "__main__":
    failures = []
    for name, args in PROBES:
        ok, detail = probe(args)
        print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
        if not ok:
            failures.append(name)
    print(f"\n{len(failures)} failure(s)")
    sys.exit(1 if failures else 0)
