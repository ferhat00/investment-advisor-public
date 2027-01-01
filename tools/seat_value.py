"""Retrospective seat value ledger: what each seat historically contributed.

Read-only over theses/, decisions/ and DECISION_LOG.md; no network. For every run folder with
reports/ it parses each round-1 seat verdict (the schema-2 JSON block first, then tolerant
plain-text shapes: `Stance:` / `Conviction:` / `Target / fair value:` lines), finds the run's final
decision (the DEC entry whose Link points at the folder, else the THESIS.md hard-call line),
and aggregates per seat and per group (lean_core / overlays / lenses). When the entry names a
stance per ticker, ticker-prefixed reports count as separate observations against their own leg.
Reports without a named leg are never compared with another leg's final call.

CLI (at least one option is required; run with no arguments prints a usage error):
  python tools/seat_value.py --asof 2026-11-13 [--theses theses] [--decisions decisions]
                             [--log DECISION_LOG.md] [--out-dir audits]
  -> JSON on stdout; with --out-dir also writes <out-dir>/seat_value-<asof>.json

Definitions (direction = long / neutral / bearish; seat LONG -> long, NEUTRAL -> neutral,
AVOID/SHORT -> bearish; decision BUY/ADD -> long, TRIM/EXIT/SELL/AVOID/DE-RISK/REDUCE -> bearish,
HOLD/PASS/WATCH/WAIT-FOR (including legacy WATCH-FOR) -> neutral because those calls allow more than
one seat stance; POLICY -> unknown):
  agree_rate     seat direction == final direction (NO_EDGE excluded, runs with a final only)
  dissent_rate   seat direction != round-1 majority direction (plurality of voting seats; runs
                 with a tie or fewer than 3 directional seats have no majority and are excluded)
  lone_dissent   a dissenter whose side holds at most two seats (itself included)
  dissent_and_final_went_seat_way
                 among dissents with a known final, share where final direction == seat direction.
                 A PROXY for "changed the call": counterfactuals are unobservable.
"""
import argparse
import datetime
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard, yahoo_symbol  # noqa: E402
from vocab import SEAT_STANCES, NON_VOTING, DECISION_TOKENS, WATCH_STANCES  # noqa: E402
import verdicts  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

# Seat groups, from config/roster.json (the activation matrix's source): the single-equity core plus
# sector-specialist, the overlays, and every other seat as an on-demand lens.
import roster as _roster  # noqa: E402
LEAN_CORE = tuple(_roster.core_seats("single-equity")) + ("sector-specialist",)
OVERLAYS = tuple(_roster.config()["overlays"])

SMALL_N = 30
FV_TOL = 0.01
LONE_MAX = 2
MIN_DIRECTIONAL = 3   # fewer directional seats than this -> no majority is defined
NOT_SEATS = {"DRAFT_CONSENSUS", "verification", "verifier"}
ALIASES = {"sell-side": "sell-side-equity", "tailrisk-cro": "tail-risk", "quant-factor": "factor",
           "value-quality": "value", "technical-momentum": "technical", "growth-garp": "growth",
           "resources": "resources-analyst", "fund": "fund-analyst", "buy-side-analyst": "buy-side",
           "quality-investor": "quality", "trade-history": "trade-historian"}

STANCE_MAP = {
    "LONG": "LONG", "LONG-LEAN": "LONG", "BUY": "LONG", "ADD": "LONG", "ACCUMULATE": "LONG",
    "SHORT": "SHORT",
    "AVOID": "AVOID", "AVOID-ADD": "AVOID", "PASS": "AVOID", "EXIT": "AVOID", "TRIM": "AVOID",
    "SELL": "AVOID", "REDUCE": "AVOID", "DE-RISK": "AVOID",
    "NEUTRAL": "NEUTRAL", "HOLD": "NEUTRAL", "WAIT": "NEUTRAL", "WAIT-FOR": "NEUTRAL",
    "WATCH": "NEUTRAL", "CAUTION": "NEUTRAL", "FLAG": "NEUTRAL", "MIXED": "NEUTRAL",
    "NO_EDGE": "NO_EDGE",
}
SEAT_DIR = {"LONG": "long", "NEUTRAL": "neutral", "AVOID": "bearish", "SHORT": "bearish"}
DEC_DIR = {"BUY": "long", "ADD": "long", "LONG": "long", "ACCUMULATE": "long",
           "TRIM": "bearish", "EXIT": "bearish", "SELL": "bearish", "AVOID": "bearish",
           "DE-RISK": "bearish", "REDUCE": "bearish", "SHORT": "bearish",
           **dict.fromkeys(WATCH_STANCES, "neutral"),
           "HOLD": "neutral", "PASS": "neutral", "NEUTRAL": "neutral"}

_STANCE_LINE = re.compile(r"^[\s>*_\-`]*\**Stance\**\s*[:=]\s*(.*)$", re.M | re.I)
_CONV_LINE = re.compile(r"^[\s>*_\-`]*\**Conviction\**\s*[:=]\s*\**\s*(\d+(?:\.\d+)?)", re.M | re.I)
_FV_LINE = re.compile(r"^[\s>*_\-`]*\**(?:Target\s*/\s*fair value|Fair value|Target|FV)\b[^:\n]*:\s*(.*)$",
                      re.M | re.I)
_NUM = r"(\d[\d,]*(?:\.\d+)?)"
_RANGE = re.compile(_NUM + r"\s*[–—\-�]+\s*[$£€]?\s*" + _NUM)
_VERDICT_HEAD = re.compile(r"^#{0,6}\s*\**VERDICT\b[^\n]*", re.M | re.I)
_LINK_RUN = re.compile(r"theses[/\\]([^/\\\s`)\]]+)")
_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


LENSES = tuple(s for s in _roster.all_seats() if s not in LEAN_CORE and s not in OVERLAYS)
KNOWN = set(LEAN_CORE) | set(OVERLAYS) | set(LENSES)
_TICKER_PREFIX = re.compile(r"^([A-Z0-9.=^\-]+)-(?=[a-z])")


def seat_name(stem):
    """Canonical seat name for a report stem, or None when the file is not a known seat report.
    Handles `-analyst`/`-investor` suffixes, aliases and a `TICKER-` prefix (some older runs)."""
    s = _TICKER_PREFIX.sub("", stem)
    for cand in (s, s[:-8] if s.endswith("-analyst") else None, s[:-9] if s.endswith("-investor") else None):
        if cand is None:
            continue
        cand = ALIASES.get(cand, cand)
        if cand in KNOWN:
            return cand
    return None


def is_round2(stem):
    s = _TICKER_PREFIX.sub("", stem)
    return s.startswith("redteam") or s.endswith("-r2") or s == "cro-postdraft"


def group_of(seat):
    return "lean_core" if seat in LEAN_CORE else "overlays" if seat in OVERLAYS else "lenses"


def _num(s):
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def _parse_fv(line):
    """Central fair value from a free-text Target line; None for n/a. A range gives its midpoint."""
    if not line or re.match(r"\W*(n/?a|none|not)\b", line.strip(), re.I):
        return None
    m = _RANGE.search(line)
    if m:
        a, b = _num(m.group(1)), _num(m.group(2))
        if a is not None and b is not None and b >= a:
            return (a + b) / 2
    m = re.search(_NUM, line)
    return _num(m.group(1)) if m else None


def parse_report(text):
    """-> dict(stance, conviction, fv, shape, reason). stance None when unparseable (reason says why)."""
    obj, _err = verdicts.extract_verdict(text)
    if obj is not None and obj.get("stance") in SEAT_STANCES:
        fr = obj.get("fair_value_range") if isinstance(obj.get("fair_value_range"), dict) else {}
        fv = fr.get("p50") if fr.get("p50") is not None else obj.get("fair_value")
        conv = obj.get("conviction")
        return {"stance": obj["stance"],
                "conviction": float(conv) if isinstance(conv, (int, float)) and not isinstance(conv, bool) else None,
                "fv": float(fv) if isinstance(fv, (int, float)) and not isinstance(fv, bool) else None,
                "shape": "json", "reason": None}
    heads = list(_VERDICT_HEAD.finditer(text))
    region = text[heads[-1].end():] if heads else text
    ms = list(_STANCE_LINE.finditer(region))
    if not ms:
        return {"stance": None, "conviction": None, "fv": None, "shape": None,
                "reason": "no verdict stance found"}
    raw = ms[0].group(1).strip().strip("*_` ").upper()
    raw = re.sub(r"\bNO[ \-]EDGE\b", "NO_EDGE", raw)
    tok = re.match(r"[A-Z][A-Z_\-]*", raw)
    stance = STANCE_MAP.get(tok.group(0).rstrip("-")) if tok else None
    if stance is None:
        return {"stance": None, "conviction": None, "fv": None, "shape": "text",
                "reason": f"unrecognised stance {raw[:20]!r}"}
    cm = _CONV_LINE.search(region)
    fm = _FV_LINE.search(region)
    return {"stance": stance, "conviction": float(cm.group(1)) if cm else None,
            "fv": _parse_fv(fm.group(1)) if fm else None, "shape": "text", "reason": None}


def _run_date(name):
    m = _DATE.search(name)
    return m.group(1) if m else None


def load_decisions(log, ddir):
    """{run_folder: entry} choosing the latest entry per folder (by date then id)."""
    import decision_scoring as ds
    by_run = {}
    for e in ds.load_entries(log, ddir):
        m = _LINK_RUN.search((e.get("link_raw") or "").replace("\\", "/"))
        if not m:
            continue
        tok = ds.graded_stance(e.get("stance_raw") or "")
        cur = by_run.get(m.group(1))
        key = (e.get("date") or "", e["id"])
        if cur is None or key > cur[0]:
            legs = ds.entry_leg_stances(e)
            final = {"id": e["id"], "token": None if legs else tok}
            if legs:
                final["leg_stances"] = legs
            by_run[m.group(1)] = (key, final)
    return {k: v[1] for k, v in by_run.items()}


def thesis_token(run_dir):
    """Decision token from the THESIS.md hard-call line (fallback); None when not found."""
    p = os.path.join(run_dir, "THESIS.md")
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    toks = "|".join(re.escape(t) for t in DECISION_TOKENS if t != "POLICY")
    for i, ln in enumerate(lines):
        if re.search(r"hard[ -]call", ln, re.I):
            blob = "\n".join(lines[i:i + 8])
            m = re.search(r"\*\*\s*(" + toks + r")\b", blob) or re.search(r"\b(" + toks + r")\b", blob)
            if m:
                return m.group(1)
    return None


def collect_run(run_dir, *, per_ticker=False):
    """Return round-1 reports grouped by ticker prefix (None for unscoped reports), plus gaps."""
    groups, unparsed, other = {}, [], []
    for path in sorted(glob.glob(os.path.join(run_dir, "reports", "*.md"))):
        stem = os.path.splitext(os.path.basename(path))[0]
        if stem in NOT_SEATS or is_round2(stem):
            continue
        name = seat_name(stem)
        if name is None:
            other.append(stem)
            continue
        prefix = _TICKER_PREFIX.match(stem) if per_ticker else None
        ticker = yahoo_symbol(prefix.group(1)) if prefix else None
        seats = groups.setdefault(ticker, {})
        if name in seats:
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        r = parse_report(text)
        seats[name] = r
        if r["stance"] is None:
            unparsed.append({"seat": name, "reason": r["reason"], **({"ticker": ticker} if ticker else {})})
    return groups, unparsed, other


def run_stats(seats):
    """Per-run derived facts: directions of voting seats, majority, fv duplicates."""
    voting = {s: SEAT_DIR[r["stance"]] for s, r in seats.items()
              if s not in OVERLAYS and s not in NON_VOTING and r["stance"] in SEAT_DIR}
    counts = {}
    for d in voting.values():
        counts[d] = counts.get(d, 0) + 1
    majority = None
    if len(voting) >= MIN_DIRECTIONAL and counts:
        top = max(counts.values())
        leaders = [d for d, c in counts.items() if c == top]
        majority = leaders[0] if len(leaders) == 1 else None
    fvs = {s: r["fv"] for s, r in seats.items()
           if s not in OVERLAYS and s not in NON_VOTING and r["fv"] is not None and r["fv"] > 0}
    dup = {}
    if len(fvs) >= 2:
        for s, v in fvs.items():
            dup[s] = any(abs(v - w) / max(v, w) <= FV_TOL for o, w in fvs.items() if o != s)
    return voting, counts, majority, dup


def _new():
    return {"runs": 0, "parsed": 0, "no_edge": 0, "agree_n": 0, "agree": 0, "maj_n": 0, "dissent": 0,
            "lone": 0, "lone_runs": [], "diss_final_n": 0, "diss_final_seat": 0, "fv_n": 0, "fv_dup": 0,
            "conv_sum": 0.0, "conv_n": 0, "first": None, "last": None}


def _add(a, b):
    for k, v in b.items():
        if k == "lone_runs":
            a[k] += v
        elif k == "first":
            a[k] = min([x for x in (a[k], v) if x], default=None)
        elif k == "last":
            a[k] = max([x for x in (a[k], v) if x], default=None)
        else:
            a[k] += v


def _ratio(n, d, nd=3):
    return round(n / d, nd) if d else None


def finish(a, voting_stats=True):
    out = {"runs": a["runs"], "parsed": a["parsed"], "small_n": a["runs"] < SMALL_N,
           "no_edge_rate": _ratio(a["no_edge"], a["parsed"])}
    if voting_stats:
        out.update({
            "agree_rate": _ratio(a["agree"], a["agree_n"]),
            "dissent_rate": _ratio(a["dissent"], a["maj_n"]),
            "dissents": a["dissent"],
            "lone_dissent_runs": a["lone_runs"][:10],
            "lone_dissent_count": a["lone"],
            "dissent_and_final_went_seat_way": _ratio(a["diss_final_seat"], a["diss_final_n"]),
            "dissents_with_final": a["diss_final_n"],
            "fv_duplicate_rate": _ratio(a["fv_dup"], a["fv_n"]),
            "mean_conviction": round(a["conv_sum"] / a["conv_n"], 2) if a["conv_n"] else None,
        })
    out["first_run"], out["last_run"] = a["first"], a["last"]
    return out


def build(theses, ddir, log, asof):
    finals = load_decisions(log, ddir)
    per_seat, per_group = {}, {}
    skipped, unparsed_all, unrecognised = [], [], {}
    final_src = {"decision_entry": 0, "thesis_md": 0, "none": 0}
    n_dirs = n_reports = 0
    for run_dir in sorted(glob.glob(os.path.join(theses, "*"))):
        if not os.path.isdir(run_dir):
            continue
        n_dirs += 1
        name = os.path.basename(run_dir)
        if not os.path.isdir(os.path.join(run_dir, "reports")):
            continue
        n_reports += 1
        try:
            fin = finals.get(name) or {}
            legs = fin.get("leg_stances", {})
            groups, unparsed, other = collect_run(run_dir, per_ticker=bool(legs))
            for stem in other:
                unrecognised[stem] = unrecognised.get(stem, 0) + 1
            if not groups:
                skipped.append({"run": name, "reason": "no round-1 seat reports"})
                continue
            if not any(r["stance"] for seats in groups.values() for r in seats.values()):
                skipped.append({"run": name, "reason": "no verdict could be parsed in any report"})
                continue
            token, src = fin.get("token"), "none"
            if legs:
                if (any(tok in DEC_DIR for tok in legs.values())
                        and any(r["stance"] for seats in groups.values() for r in seats.values())):
                    src = "decision_entry"
            elif token in DEC_DIR:
                src = "decision_entry"
            else:
                token = thesis_token(run_dir)
                if token:
                    src = "thesis_md"
            final_src[src] += 1
            date = _run_date(name)
            for u in unparsed:
                unparsed_all.append({"run": name, **u})
            for tk, seats in groups.items():
                final_dir = DEC_DIR.get(legs.get(tk) if legs else token)
                voting, counts, majority, dup = run_stats(seats)
                label = f"{name} ({tk})" if tk else name
                for seat, r in seats.items():
                    a = _new()
                    a["runs"] = 1
                    a["first"] = a["last"] = date
                    is_overlay = seat in OVERLAYS
                    if r["stance"] is not None:
                        a["parsed"] = 1
                    if r["stance"] == "NO_EDGE":
                        a["no_edge"] = 1
                    elif r["conviction"] is not None and not is_overlay:
                        a["conv_sum"], a["conv_n"] = r["conviction"], 1
                    if seat in dup:
                        a["fv_n"], a["fv_dup"] = 1, int(dup[seat])
                    if seat in voting:
                        d = voting[seat]
                        if final_dir:
                            a["agree_n"], a["agree"] = 1, int(d == final_dir)
                        if majority:
                            a["maj_n"] = 1
                            if d != majority:
                                a["dissent"] = 1
                                if counts[d] <= LONE_MAX:
                                    a["lone"], a["lone_runs"] = 1, [label]
                                if final_dir:
                                    a["diss_final_n"], a["diss_final_seat"] = 1, int(final_dir == d)
                    _add(per_seat.setdefault(seat, _new()), a)
                    _add(per_group.setdefault(group_of(seat), _new()), a)
        except Exception as e:  # a folder we cannot handle is counted, never fatal
            skipped.append({"run": name, "reason": f"{type(e).__name__}: {e}"})
    seats_out = {}
    for seat, a in sorted(per_seat.items(), key=lambda kv: (-kv[1]["runs"], kv[0])):
        seats_out[seat] = {"group": group_of(seat), **finish(a, voting_stats=seat not in OVERLAYS)}
    groups = {}
    for g in ("lean_core", "overlays", "lenses"):
        a = per_group.get(g, _new())
        groups[g] = finish(a, voting_stats=g != "overlays")
        groups[g].pop("lone_dissent_runs", None)
        groups[g]["seats"] = sorted(s for s in per_seat if group_of(s) == g)
    reasons = {}
    for u in unparsed_all:
        reasons[u["reason"]] = reasons.get(u["reason"], 0) + 1
    return {
        "asof": asof, "run_folders": n_dirs, "runs_with_reports": n_reports,
        "final_decision_source": final_src,
        "seats": seats_out, "groups": groups,
        "skipped": skipped,
        "unrecognised_files": {"count": sum(unrecognised.values()),
                               "by_stem": dict(sorted(unrecognised.items(), key=lambda kv: -kv[1])[:40])},
        "unparsed": {"count": len(unparsed_all), "by_reason": reasons, "examples": unparsed_all[:25]},
        "read_me": [
            "Proxy only: 'dissent_and_final_went_seat_way' counts dissents where the final call matched the "
            "seat rather than the majority. We cannot observe the counterfactual, so it does not prove the "
            "seat changed the call.",
            "Seats are mostly one model under different personas, so agreement and dissent are correlated "
            "and rates overstate independent information; do not read them as independent votes.",
            f"Small n: seats with runs < {SMALL_N} are flagged small_n; treat their rates as anecdotes.",
            "Directions: HOLD/PASS/WATCH/WAIT-FOR/WATCH-FOR map to neutral and POLICY to unknown; older plain-text "
            "verdicts are mapped (HOLD, WAIT, WATCH, CAUTION -> NEUTRAL; PASS, EXIT, TRIM -> AVOID).",
            "Lean-core seats are present in more runs only because of when the roster was lean; lens seats "
            "were often spawned on a condition, so cross-group rates are not like for like.",
            "Overlay seats (cro, wrapper-tax, trade-historian) are non-voting: presence counted, no dissent "
            "statistics.",
            "fv_duplicate_rate uses a 1% tolerance across voting seats' parsed fair values (range midpoint "
            "for older range-style lines); mean_conviction excludes NO_EDGE.",
        ],
    }


def main():
    if len(sys.argv) < 2:
        print('{"error": "usage: seat_value.py [--theses DIR] [--decisions DIR] [--log FILE] '
              '[--out-dir DIR] [--asof YYYY-MM-DD] (at least one option required)"}')
        sys.exit(2)
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--theses", default=os.path.join(ROOT, "theses"))
    ap.add_argument("--decisions", default=os.path.join(ROOT, "decisions"))
    ap.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    ap.add_argument("--out-dir")
    ap.add_argument("--asof", default=datetime.date.today().isoformat())
    a = ap.parse_args()
    res = build(a.theses, a.decisions, a.log, a.asof)
    if a.out_dir:
        import json
        os.makedirs(a.out_dir, exist_ok=True)
        path = os.path.join(a.out_dir, f"seat_value-{a.asof}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
        res["wrote"] = [path]
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
