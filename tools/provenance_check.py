"""Numeric provenance check for THESIS.md: can every number in the decision sections be traced?

A committee memo is where a hand-typed or misremembered figure does the most damage, and an LLM
asked to read a filing gets figures wrong often enough that "it is in the memo" proves nothing.
This tool takes every number in THESIS.md from the top through section 7 (decision card,
snapshot, question, outside view, scenario tree, hard call, committee table, red team, dissents
and portfolio fit: NAV, cluster %, tranche sizes) and looks for it in what the run actually holds:

  pack     every numeric value in the run's *.json pack files (data_pack, valuation_*, risk, ...)
  facts    sources/filing_facts.json (reported figures with their source quote)
  digest   SHARED_DIGEST.md and HOUSE_VIEW.md
  reports  reports/*.md, DRAFT_CONSENSUS.md and verdicts.json (a seat's fair value is a source)

A number matches when a source value ROUNDS to it at the precision it is written at ("131.4"
matches 131.37, not 131.9), allowing the usual restatements (in thousands / millions / billions,
a fraction as a percent). Long numeric arrays (price paths, simulation draws) are not sources.
Section numbers, dates, years and small counts are not checked. A figure written `2745p` is a
pence price and IS checked (as written, or as pounds: 27.45); unit suffixes such as 5y or 3x are not. Arithmetic done in the memo
itself (a probability-weighted EV, an upside %) is recognised only when it follows from sourced
numbers on the same or the three preceding lines.

How much this proves depends on the number. A run folder holds thousands of values, so a
two-digit integer will match something by chance; a price to the penny will not. The output
therefore reports `false_accept_rate`: the share of RANDOM numbers, drawn at the same precision
and range as the memo's, that would have passed the SOURCES. Memo arithmetic ("derived" matches)
is a second, looser pool: `false_accept_rate_incl_derived` also lets a random number pass through
the derived pool of each line that needed it. Read a clean result against that rate. An
earlier draft of this tool matched within 0.5% and passed 96-99% of random numbers.

Exit 1 when anything is left unsourced, listing each number with its line, and also when no
number was checked at all (`reason: "no numbers checked"`: a pass that checked nothing proves nothing). A number that is
right but untraceable is fixed by adding it to sources/filing_facts.json with its quote, which is
the point. Same idea as the X-post guard in tools/x_post.py, applied to the memo.

CLI:
  python provenance_check.py <run_dir>/THESIS.md [--pack <run_dir>] [--tolerance 0.005]
                             [--through 7] [--allow N ...]
"""
import argparse
import bisect
import glob
import json
import os
import re
import sys

from common import jprint, main_guard

TOLERANCE = 0.0          # extra relative slack on top of rounding; 0 = written precision only
SCALES = (1.0, 1e-3, 1e-6, 1e-9)   # raw, and restated in thousands / millions / billions
MAX_ARRAY = 8            # a list of more numbers than this is a series, not a set of facts
_NUM = re.compile(r"(?<![A-Za-z0-9_.])[-+]?\d[\d,]*(?:\.\d+)?")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b|\b\d{1,2}:\d{2}\b")
_ID = re.compile(r"DEC-\d{8}-\d{6}|DEC-\d{3,}|\b[A-Z]{1,5}\d+[A-Z]?\b|\b\d+[A-Za-z]{1,3}\b(?<!\d[kKmMbB])(?<!bn)(?<!bp)(?<!bps)(?<!\d[pP])")
# `2745p` is a PENCE price: data, so it is never blanked with the unit suffixes above (5y, 12m, 3x).
_PENCE = re.compile(r"p(?![A-Za-z0-9])")
_HEADING = re.compile(r"^#{1,6}\s")
_SECTION = re.compile(r"^##\s+(\d+)[a-z]?\.")


def _to_float(tok):
    return float(tok.replace(",", "").lstrip("+"))


def _decimals(tok):
    t = tok.replace(",", "")
    return len(t.split(".")[1]) if "." in t else 0


def flatten(obj, out=None):
    """Finite numbers in a parsed JSON value, skipping long numeric arrays (time series, draws)."""
    out = [] if out is None else out
    if isinstance(obj, bool) or obj is None:
        return out
    if isinstance(obj, (int, float)):
        if obj == obj and abs(obj) != float("inf"):
            out.append(float(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            flatten(v, out)
    elif isinstance(obj, (list, tuple)):
        nums = [v for v in obj if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if len(nums) > MAX_ARRAY and len(nums) >= 0.8 * len(obj):
            return out
        for v in obj:
            flatten(v, out)
    elif isinstance(obj, str):
        for m in _NUM.finditer(obj):   # numbers quoted inside strings ("FV 154 vs price 131")
            try:
                out.append(_to_float(m.group(0)))
            except ValueError:
                pass
    return out


def text_numbers(text):
    return [_to_float(m.group(0)) for m in _NUM.finditer(_DATE.sub(" ", text))]


def load_sources(pack_dir, thesis_path=None):
    """{class: [numbers]} from the run folder. Missing pieces are simply absent."""
    src = {"pack": [], "facts": [], "digest": [], "reports": []}
    for p in sorted(glob.glob(os.path.join(pack_dir, "*.json"))):
        name = os.path.basename(p)
        # model ids and timestamps; and the call itself, which must not source its own numbers
        if name in ("models.json", "decision.json"):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        src["reports" if name == "verdicts.json" else "pack"] += flatten(data)
    fp = os.path.join(pack_dir, "sources", "filing_facts.json")
    if os.path.isfile(fp):
        try:
            with open(fp, encoding="utf-8") as fh:
                src["facts"] += flatten(json.load(fh))
        except (OSError, ValueError):
            pass
    for name, cls in (("SHARED_DIGEST.md", "digest"), ("HOUSE_VIEW.md", "digest"), ("news_notes.md", "digest"),
                      ("DRAFT_CONSENSUS.md", "reports")):
        p = os.path.join(pack_dir, name)
        if os.path.isfile(p):
            with open(p, encoding="utf-8", errors="replace") as fh:
                src[cls] += text_numbers(fh.read())
    for p in sorted(glob.glob(os.path.join(pack_dir, "reports", "*.md"))):
        with open(p, encoding="utf-8", errors="replace") as fh:
            src["reports"] += text_numbers(fh.read())
    return src


class Index:
    """Sorted |values| for rounding lookups: is there a source value v with round(v * scale, d) == x?
    A fraction below 1 may also be read as a percent (0.137 -> 13.7)."""

    def __init__(self, values, scales=SCALES, pct=True):
        vals = set()
        for v in values:
            a = abs(v)
            for s in scales:
                vals.add(a * s)
            if pct and a < 1:
                vals.add(a * 100.0)
        self.v = sorted(vals)

    def has(self, x, tol, decimals=0):
        x = abs(x)
        band = 0.5 * 10 ** (-decimals) + tol * x
        i = bisect.bisect_left(self.v, x - band)
        return i < len(self.v) and self.v[i] <= x + band * (1 + 1e-9)


DEFAULT_THROUGH = 7      # ORCHESTRATOR template: 0-3 decision, 4-6 committee/red team/dissents, 7 portfolio fit


def decision_text(text, through=DEFAULT_THROUGH):
    """THESIS.md from the top up to (not including) the first numbered section after `through`."""
    out = []
    for ln in text.splitlines():
        m = _SECTION.match(ln)
        if m and int(m.group(1)) > through:
            break
        out.append(ln)
    return out


LOCAL_LINES = 3


def false_accept_rate(rows, idx, tolerance, n=400, seed=0):
    """Share of random numbers, drawn log-uniformly over the memo's own range at each checked
    number's precision, that the sources would have matched. The honest denominator for `ok`."""
    import math
    import random
    vals = [abs(r["value"]) for r in rows if abs(r["value"]) > 0]
    if len(vals) < 5:
        return None
    rng = random.Random(seed)
    lo, hi = math.log(min(vals)), math.log(max(vals))
    decs = [r["decimals"] for r in rows]
    hit = 0
    for _ in range(n):
        d = rng.choice(decs)
        x = round(math.exp(rng.uniform(lo, hi)), d)
        hit += any(i.has(x, tolerance, d) for i in idx.values())
    return round(hit / n, 3)


def _skip(tok, val, line, start):
    if val == int(val) and abs(val) <= 12 and "." not in tok:
        return True                                      # small counts, list numbers, "3 tranches"
    if 1900 <= val <= 2100 and "." not in tok and "," not in tok:
        return True                                      # years
    before = line[max(0, start - 2):start]
    return before.endswith("§") or before.endswith("#")


def _derived_pool(r, rows, tolerance):
    """Index of values the memo could have derived from SOURCED numbers on the same or the 3
    preceding lines (differences, sums, ratios, probability-weighted EVs), or None."""
    near = sorted({q["value"] for q in rows if q["source"] and q is not r and 0 <= r["line"] - q["line"] <= LOCAL_LINES})
    if len(near) < 2:
        return None
    derived = set()
    for a in near:
        for b in near:
            if a != b and b:
                derived.update((a - b, a + b, (a / b - 1.0) * 100.0, a / b * 100.0, a / b, a * b, a * b / 100.0))
    probs = [x for x in near if 0 < x < 1] + [x / 100.0 for x in near if 1 <= x < 100]
    lv = [x for x in near if x >= 1][:12]
    for i, p1 in enumerate(probs):
        for p2 in probs[i:]:
            p3 = 1.0 - p1 - p2
            if p3 < -1e-9:
                continue
            for a in lv:
                for b in lv:
                    derived.add(p1 * a + p2 * b)
                    if p3 > 1e-9:
                        for c in lv:
                            derived.add(p1 * a + p2 * b + p3 * c)
    return Index(derived, scales=(1.0,), pct=False)


def false_accept_rate_incl_derived(rows, idx, pools, tolerance, n=100, seed=1):
    """Like false_accept_rate, but a random number also passes if it falls in the derived pool of
    a line that needed one. Rows without a pool contribute their source-only rate."""
    import math
    import random
    vals = [abs(r["value"]) for r in rows if abs(r["value"]) > 0]
    if len(vals) < 5:
        return None
    rng = random.Random(seed)
    lo, hi = math.log(min(vals)), math.log(max(vals))
    hit = tot = 0
    for r in rows:
        pool = pools.get(id(r))
        for _ in range(n if pool is not None else 0):
            d = r["decimals"]
            x = round(math.exp(rng.uniform(lo, hi)), d)
            hit += any(i.has(x, tolerance, d) for i in idx.values()) or pool.has(x, tolerance, d)
            tot += 1
    return round(hit / tot, 3) if tot else None


def check(thesis_text, sources, tolerance=TOLERANCE, through=DEFAULT_THROUGH, allow=()):
    idx = {k: Index(v) for k, v in sources.items()}
    order = ("facts", "pack", "digest", "reports")
    rows, found = [], []
    for n, line in enumerate(decision_text(thesis_text, through), 1):
        if _HEADING.match(line):
            body = re.sub(r"^#{1,6}\s+\d+[a-z]?\.?", "", line)
        else:
            body = line
        body = _ID.sub(lambda m: " " * len(m.group(0)), _DATE.sub(lambda m: " " * len(m.group(0)), body))
        for m in _NUM.finditer(body):
            tok = m.group(0)
            try:
                val = _to_float(tok)
            except ValueError:
                continue
            if _skip(tok, val, body, m.start()) or any(abs(val - a) < 1e-9 for a in allow):
                continue
            dec = _decimals(tok)
            cls = next((c for c in order if idx[c].has(val, tolerance, dec)), None)
            if cls is None and _PENCE.match(body, m.end()):
                # pence price: a source may hold it in pounds (2745p = 27.45)
                cls = next((c for c in order if idx[c].has(val / 100.0, tolerance, dec + 2)), None)
            rows.append({"line": n, "number": tok, "value": val, "decimals": dec, "source": cls,
                         "context": line.strip()[:110]})
            if cls:
                found.append(val)
    # arithmetic done in the memo, from SOURCED numbers on the same or the 3 preceding lines only
    pools = {}
    for r in rows:
        if r["source"] is not None:
            continue
        pool = _derived_pool(r, rows, tolerance)
        if pool is None:
            continue
        pools[id(r)] = pool
        if pool.has(r["value"], tolerance, r["decimals"]):
            r["source"] = "derived"
    unsourced = [r for r in rows if r["source"] is None]
    by = {}
    for r in rows:
        by[r["source"] or "unsourced"] = by.get(r["source"] or "unsourced", 0) + 1
    n = len(rows)
    far = false_accept_rate(rows, idx, tolerance)
    far_d = false_accept_rate_incl_derived(rows, idx, pools, tolerance) if pools else far
    return {"ok": not unsourced and n > 0, "numbers_checked": n, "by_source": by, "false_accept_rate": far,
            "false_accept_rate_incl_derived": far_d, "derived_matches": by.get("derived", 0),
            "reason": "no numbers checked" if n == 0 else None,
            "power_note": ("low power: most random numbers would pass, so a clean result says little"
                           if far is not None and far > 0.5 else None),
            "pass_rate": round((n - len(unsourced)) / n, 4) if n else None,
            "unsourced": [{k: r[k] for k in ("line", "number", "context")} for r in unsourced],
            "tolerance": tolerance, "sections": f"top through section {through}",
            "fix": "add each unsourced figure to sources/filing_facts.json with its source quote, "
                   "or correct it" if unsourced else None}


_FACT_ID = re.compile(r"\bF-[0-9a-f]{8}\b")


def fact_id_check(text, pack_dir):
    """Digest fact ids ([F-xxxxxxxx], tools/digest.py) cited in the memo must exist in digest_facts.json.
    -> {"cited": n, "unknown": [ids]} or None when the memo cites none."""
    cited = sorted(set(_FACT_ID.findall(text)))
    if not cited:
        return None
    try:
        with open(os.path.join(pack_dir, "digest_facts.json"), encoding="utf-8") as fh:
            known = json.load(fh).get("facts") or {}
    except (OSError, ValueError):
        known = {}
    return {"cited": len(cited), "unknown": [i for i in cited if i not in known]}


def main():
    ap = argparse.ArgumentParser(description="Trace the numbers in THESIS.md to the run's data")
    ap.add_argument("thesis")
    ap.add_argument("--pack", default=None, help="run folder (default: the folder holding THESIS.md)")
    ap.add_argument("--tolerance", type=float, default=TOLERANCE)
    ap.add_argument("--through", type=int, default=DEFAULT_THROUGH, help="check from the top through this numbered section")
    ap.add_argument("--allow", type=float, nargs="*", default=[], help="numbers to accept without a source")
    a = ap.parse_args()
    pack = a.pack or os.path.dirname(os.path.abspath(a.thesis))
    with open(a.thesis, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    sources = load_sources(pack)
    res = check(text, sources, a.tolerance, a.through, a.allow)
    res["sources_loaded"] = {k: len(v) for k, v in sources.items()}
    fid = fact_id_check(text, pack)
    if fid is not None:
        res["fact_ids"] = fid
        if fid["unknown"]:
            res["ok"] = False
            res["fact_id_note"] = "cited digest fact id(s) not in digest_facts.json: " + ", ".join(fid["unknown"])
    if not any(sources.values()):
        res["ok"] = False
        res["error_note"] = f"no pack files, digest or reports found in {pack}"
    jprint(res)
    if not res["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main_guard(main)
