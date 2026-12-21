"""Noise audit: the same question asked twice (or more), compared run by run.

Seats read only SHARED_DIGEST.md (committed), so re-running the seats on an old run folder is
reproducible; this tool compares the outcomes of two or more such runs. Read-only, no network.
Each run folder supplies its seat rows from verdicts.json, or, when absent, from an in-process
verdicts.tally_run(). Legacy folders without a run manifest cannot be tallied and are listed
under `skipped`.

CLI:
  python tools/noise_audit.py <run_a> <run_b> [<run_c> ...] [--out audits/noise-2026Q4.json] [--label TEXT]
  -> JSON on stdout (and to --out)

Per seat present in at least two runs: stance per run and `stance_flip`, the overlay adjustment per
run and `overlay_flip` (overlay seats always vote NEUTRAL, so their call is the adjustment), the
seat's own `sizing_pct_nav` per run and its range in percentage points, p_thesis values and range,
fair-value central values and relative range (% of the mean), conviction range. A seat counts as
`flipped` when its stance or its overlay adjustment changed. Committee level: median p_thesis and
median fair value per run with their ranges, share of seats that flipped, (when every folder has
size_book.json) the size in % NAV per run and its range, and the widest per-seat sizing range.
size_book.json is an input to the seats: when the runs share it, its range is zero by construction,
so an audit of one seat (an overlay) rests on the per-seat sizing range.
`verdict` is `within_band` when the committee sizing range and every per-seat sizing range are under
SIZE_BAND_PP and at most FLIP_BAND of seats flipped, else `noisy`. If no sizing is available the
verdict rests on flips alone and says so.
A verdicts.json written before rows carried `sizing_pct_nav` is re-tallied from the reports when
they are still there.
"""
import argparse
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402
import verdicts  # noqa: E402

SIZE_BAND_PP = 1.0     # sizing range (percentage points of NAV) must be under this
FLIP_BAND = 0.20       # share of seats whose stance flipped must be at most this


def _is_num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_run(run_dir):
    """-> (rows, size_pct_nav|None, error|None)."""
    if not os.path.isdir(run_dir):
        return None, None, "not a directory"
    res = _read_json(os.path.join(run_dir, "verdicts.json"))
    if (isinstance(res, dict) and isinstance(res.get("rows"), list) and res["rows"]
            and not any(isinstance(r, dict) and "sizing_pct_nav" in r for r in res["rows"])):
        try:  # older verdicts.json without per-seat sizing: prefer the reports if they still tally
            fresh = verdicts.tally_run(run_dir)
            if fresh.get("status") == "ok" and fresh.get("rows"):
                res = fresh
        except Exception:
            pass
    if not isinstance(res, dict) or not isinstance(res.get("rows"), list):
        try:
            res = verdicts.tally_run(run_dir)
        except Exception as e:  # unreadable folder is skipped, not fatal
            return None, None, f"tally failed: {type(e).__name__}: {e}"
    if res.get("status") != "ok":
        return None, None, f"no tally ({res.get('status', 'unknown')})"
    sb = _read_json(os.path.join(run_dir, "size_book.json"))
    size = sb.get("size_pct_nav") if isinstance(sb, dict) and _is_num(sb.get("size_pct_nav")) else None
    return [r for r in res["rows"] if isinstance(r, dict) and r.get("seat")], size, None


def _vals(items, key):
    return [r[key] for r in items if _is_num(r.get(key))]


def _range(xs):
    return round(max(xs) - min(xs), 4) if len(xs) >= 2 else None


def _rel_range(xs):
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return round((max(xs) - min(xs)) / abs(m) * 100, 2) if m else None


def audit(run_dirs, label=None):
    runs, skipped = {}, []
    for d in run_dirs:
        rows, size, err = load_run(d)
        name = os.path.basename(os.path.normpath(d))
        if err:
            skipped.append({"run": name, "reason": err})
        else:
            runs[name] = {"rows": {r["seat"]: r for r in rows}, "size": size}
    names = list(runs)
    out = {"label": label, "runs": names, "skipped": skipped, "thresholds":
           {"size_band_pp": SIZE_BAND_PP, "flip_band": FLIP_BAND}}
    if len(names) < 2:
        out["verdict"] = "insufficient_runs"
        return out
    seats = {}
    for s in sorted({s for r in runs.values() for s in r["rows"]}):
        present = [(n, runs[n]["rows"][s]) for n in names if s in runs[n]["rows"]]
        if len(present) < 2:
            continue
        rows = [r for _, r in present]
        stances = {n: r.get("stance") for n, r in present}
        overlays = {n: r.get("overlay") for n, r in present}
        has_ov = any(v is not None for v in overlays.values())
        ov_flip = has_ov and len(set(overlays.values())) > 1
        pt, fv, cv = _vals(rows, "p_thesis"), _vals(rows, "fair_value"), _vals(rows, "conviction")
        sp = _vals(rows, "sizing_pct_nav")
        st_flip = len(set(stances.values())) > 1
        seats[s] = {"stance": stances, "stance_flip": st_flip,
                    "overlay": overlays if has_ov else None,
                    "overlay_flip": ov_flip, "flipped": st_flip or ov_flip,
                    "sizing_pct_nav": {n: r.get("sizing_pct_nav") for n, r in present},
                    "sizing_range_pp": _range(sp),
                    "p_thesis": {n: r.get("p_thesis") for n, r in present}, "p_thesis_range": _range(pt),
                    "fair_value": {n: r.get("fair_value") for n, r in present},
                    "fair_value_rel_range_pct": _rel_range(fv), "conviction_range": _range(cv)}
    flips = sum(1 for v in seats.values() if v["flipped"])
    share = round(flips / len(seats), 3) if seats else None
    med_p = {n: round(statistics.median(p), 4) if (p := _vals(runs[n]["rows"].values(), "p_thesis")) else None
             for n in names}
    med_fv = {n: round(statistics.median(f), 4) if (f := _vals(runs[n]["rows"].values(), "fair_value")) else None
              for n in names}
    mp = [v for v in med_p.values() if v is not None]
    mf = [v for v in med_fv.values() if v is not None]
    sizes = {n: runs[n]["size"] for n in names}
    sz = [v for v in sizes.values() if v is not None]
    size_complete = len(sz) == len(names)
    size_range = _range(sz) if size_complete else None
    seat_ranges = {s: v["sizing_range_pp"] for s, v in seats.items() if v["sizing_range_pp"] is not None}
    seat_max = max(seat_ranges.values()) if seat_ranges else None
    widest = max(seat_ranges, key=seat_ranges.get) if seat_ranges else None
    out.update({"seats": seats, "committee": {
        "seats_compared": len(seats), "seats_flipped": flips, "share_flipped": share,
        "median_p_thesis": med_p, "median_p_thesis_range": _range(mp),
        "median_fair_value": med_fv, "median_fair_value_rel_range_pct": _rel_range(mf),
        "size_pct_nav": sizes if sz else None, "size_range_pp": size_range,
        "seat_sizing_max_range_pp": seat_max, "seat_sizing_widest": widest}})
    flip_ok = share is not None and share <= FLIP_BAND
    ranges = [x for x in (size_range, seat_max) if x is not None]
    if not ranges:
        out["verdict"] = "within_band" if flip_ok else "noisy"
        out["verdict_note"] = "sizing not available for every run; verdict rests on stance flips only"
    else:
        out["verdict"] = "within_band" if (max(ranges) < SIZE_BAND_PP and flip_ok) else "noisy"
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("runs", nargs="+", help="two or more run folders")
    ap.add_argument("--out")
    ap.add_argument("--label")
    a = ap.parse_args()
    if len(a.runs) < 2:
        print(json.dumps({"error": "noise_audit needs at least two run folders"}))
        sys.exit(2)
    res = audit(a.runs, a.label)
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
