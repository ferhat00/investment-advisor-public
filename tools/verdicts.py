"""Machine-readable seat verdicts: lint reports and build the vote tally.

Each seat report ends with a `## VERDICT — <seat>` heading followed by a fenced ```json
block (schema 1, see vocab.py for the vocabulary). Runs whose folder has no
run_manifest.json with an integer `schema` are LEGACY and are skipped, never failed.

  python verdicts.py lint  <run_dir> [--strict]   validate every reports/*.md
  python verdicts.py tally <run_dir> [--write]    vote table + tally (verdicts.json with --write)

Overall lint status: invalid = any invalid seat or manifest-level error;
degraded = no errors but quorum failed or a roster seat has no report; else ok.
"""
import argparse
import glob
import json
import os
import re

from vocab import (CORE_SIX, EXPRESSIONS, NON_VOTING, OVERLAY_ADJUSTMENTS,
                   REDTEAM_SEATS, SEAT_STANCES)

_HEADING = re.compile(r"^##\s+VERDICT\b.*$", re.MULTILINE)
_FENCE = re.compile(r"```json[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.DOTALL)
_DIGEST_BAD = re.compile(r"DEC-\d|HALT-ADDS|\bMandate\b|User angle")
_FACT_CITE = re.compile(r"\bF-[0-9a-f]{8}\b")
# Anchors: a street price target or consensus rating shown to a seat before it commits to its own
# number pulls that number toward it (and "ignore the anchor" prompts do not undo it). They
# belong in HOUSE_VIEW.md, which round-1 voting seats never read.
_DIGEST_ANCHOR = re.compile(r"analyst_target|\bprice target|\btarget price|\bstreet (?:target|PT|mean|high|low)"
                            r"|\bconsensus (?:target|PT|rating)|\bmean target|\bPT\s*[$€£]|\bPT of\b", re.I)
# Runs whose folder-name date is strictly after this get the stricter lint (leaks and missing THESIS
# sections are errors, round-1 isolation, simulated-run labelling, manifest required, fv_method).
# Older folders and folders with no leading date keep the original warning-only behaviour.
STRICT_FROM = "2026-11-12"
MODELS_FROM = "2026-12-19"     # runs dated after this must carry a correct models.json and a schema'd manifest
FV_METHODS = ("three_stage_dcf", "dcf", "reverse_dcf", "epv", "rim", "comps", "sotp", "ddm", "nav",
              "scenario_ev")
_FV_OTHER = re.compile(r"other:[a-z0-9][a-z0-9_]*")
FV_DUP_TOL = 0.01
SCHEMAS = (1, 2)
DIRECTIONAL = ("LONG", "SHORT", "AVOID")
THESIS_SECTIONS = ("Decision card", "Outside view", "Pre-mortem", "What changed")
QUORUM_RATIO = 0.8
SPLIT_SHARE = 0.4


_SIM_PHRASE = "simulated committee (single agent)"
_SIM_STATS = (
    ("median P", re.compile(r"\bmedian\s+P\b|\bmedian\s+P[-_(]")),
    ("IQR", re.compile(r"\bIQR\b|\binter-?quartile\b", re.I)),
    ("vote ratio", re.compile(
        r"\b\d{1,2}\s+of\s+(?:the\s+)?\d{1,2}\s+(?:seats?|votes?|voting|lenses|LONG|AVOID|SHORT|NEUTRAL)\b"
        r"|\b\d{1,2}\s*[/:]\s*\d{1,2}\s+(?:split|votes?|seats?)\b"
        r"|(?<![\d:/])\b\d{1,2}:\d{1,2}\b(?![:/])(?=[^\n]{0,30}\b(?:seats?|votes?|LONG|AVOID)\b)"
        r"|\b(?:seats?|votes?|LONG|AVOID)\b[^\n]{0,30}(?<![\d:/])\b\d{1,2}:\d{1,2}\b(?![:/\d])")),
)
_BOOK_WORDS = r"(?:our|the user's|current|existing)\s+book\b"
_BOOK_LIMIT = re.compile(
    r"\bHALT-ADDS\b|\bcluster cap\b"
    r"|" + _BOOK_WORDS + r"[^.\n]{0,60}\d\s*%\s*NAV"
    r"|\d\s*%\s*NAV[^.\n]{0,60}" + _BOOK_WORDS)
_ISOLATION_FIXED = (
    ("HOUSE_VIEW", re.compile(r"HOUSE_VIEW")),
    ("DRAFT_CONSENSUS", re.compile(r"DRAFT_CONSENSUS")),
    ("portfolio_context.json", re.compile(r"portfolio_context\.json")),
    ("size_book", re.compile(r"size_book")),
    ("DEC id", re.compile(r"DEC-\d")),
    ("book-limit language", _BOOK_LIMIT),
)


def _run_date(run_dir):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", os.path.basename(os.path.normpath(run_dir)))
    return m.group(1) if m else None


def is_strict_run(run_dir):
    """True when the folder-name date is strictly after STRICT_FROM (undated folders never are)."""
    d = _run_date(run_dir)
    return bool(d and d > STRICT_FROM)


def _excerpt(text, m, width=40):
    a, b = max(0, m.start() - width), min(len(text), m.end() + width)
    return " ".join(text[a:b].split())


_BOOK_PATTERNS = ("portfolio_context.json", "size_book", "book-limit language")


def isolation_violations(seat, text, roster, book_is_subject=False):
    """Round-1 isolation hits for one voting seat's report: [{kind, seat, pattern, excerpt}].

    `book_is_subject` (a portfolio-action run): the book IS the question, so the book snapshot,
    sizing output and limit language are legitimate inputs; the house view, the draft, DEC ids
    and other seats' verdicts stay off limits."""
    hits = []

    def add(label, m):
        hits.append({"kind": "round1_isolation", "seat": seat, "pattern": label, "excerpt": _excerpt(text, m)})
    for label, rx in _ISOLATION_FIXED:
        if book_is_subject and label in _BOOK_PATTERNS:
            continue
        m = rx.search(text)
        if m:
            add(label, m)
    for other in roster:
        if other == seat:
            continue
        esc = re.escape(other)
        m = re.search(r"reports[/\\]" + esc + r"(?:\.md)?(?![\w-])", text)
        if m:
            add(f"reports/{other}.md", m)
        m = re.search(r"(?<![\w-])" + esc + r"[\u2019']s\s+(?:verdict|fair value|target|stance)\b", text)
        if m:
            add(f"{other}'s verdict", m)
    return hits


def simulated_presentation_errors(run_dir):
    """[{kind, pattern, excerpt}] when a simulated run's THESIS.md is not labelled, or shows committee stats."""
    p = os.path.join(run_dir, "THESIS.md")
    if not os.path.isfile(p):
        return []
    with open(p, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    out = []
    head = "\n".join(text.splitlines()[:30]).lower()
    if _SIM_PHRASE not in head:
        out.append({"kind": "simulated_presented_as_committee", "pattern": "label",
                    "excerpt": f"THESIS.md must say '{_SIM_PHRASE}' within its first 30 lines"})
    for label, rx in _SIM_STATS:
        m = rx.search(text)
        if m:
            out.append({"kind": "simulated_presented_as_committee", "pattern": label,
                        "excerpt": _excerpt(text, m)})
    return out


def _is_num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def extract_verdict(text):
    """Return (obj, error). obj is the LAST ```json block after a `## VERDICT` heading."""
    m = _HEADING.search(text)
    if not m:
        return None, "no '## VERDICT' heading"
    blocks = _FENCE.findall(text[m.end():])
    if not blocks:
        return None, "no ```json block after VERDICT heading"
    try:
        obj = json.loads(blocks[-1])
    except ValueError as e:
        return None, f"verdict JSON does not parse: {e}"
    if not isinstance(obj, dict):
        return None, "verdict JSON is not an object"
    return obj, None


def _num_or_null(obj, key, errs):
    if key in obj and obj[key] is not None and not _is_num(obj[key]):
        errs.append(f"{key} must be a number or null")


def _str_list(obj, key, errs):
    v = obj.get(key)
    if v is None:
        return
    if not isinstance(v, list) or not all(isinstance(i, str) for i in v):
        errs.append(f"{key} must be a list of strings")
    elif len(v) > 5:
        errs.append(f"{key} has more than 5 items")


def validate_verdict(obj, seat_stem):
    """Return a list of error strings (empty = valid)."""
    errs = []
    for k in ("schema", "seat", "round", "stance", "conviction", "summary"):
        if k not in obj or obj[k] is None:
            errs.append(f"missing required field: {k}")
    if "schema" in obj and (isinstance(obj["schema"], bool) or obj["schema"] not in SCHEMAS):
        errs.append("schema must be 1 or 2")
    if isinstance(obj.get("seat"), str) is False and obj.get("seat") is not None:
        errs.append("seat must be a string")
    if obj.get("round") is not None and (isinstance(obj["round"], bool) or obj["round"] not in (1, 2)):
        errs.append("round must be 1 or 2")
    if obj.get("stance") is not None and obj["stance"] not in SEAT_STANCES:
        errs.append(f"stance {obj['stance']!r} not in {list(SEAT_STANCES)}")
    c = obj.get("conviction")
    if c is not None and (not _is_num(c) or not 0 <= c <= 10):
        errs.append("conviction must be a number 0-10")
    if obj.get("summary") is not None and not (isinstance(obj["summary"], str) and obj["summary"].strip()):
        errs.append("summary must be a non-empty string")
    h = obj.get("horizon_months")
    if h is not None and not (isinstance(h, list) and len(h) == 2 and all(_is_num(i) for i in h)):
        errs.append("horizon_months must be a list of 2 numbers")
    for k in ("fair_value", "entry_max", "sizing_pct_nav"):
        _num_or_null(obj, k, errs)
    inv = obj.get("invalidation")
    if inv is not None:
        if not isinstance(inv, dict):
            errs.append("invalidation must be an object or null")
        else:
            _num_or_null(inv, "price", errs)
    p = obj.get("p_thesis")
    if p is not None and (not _is_num(p) or not 0 <= p <= 1):
        errs.append("p_thesis must be a probability 0-1 (not a percent)")
    if obj.get("schema") == 2 and p is None and obj.get("stance") in DIRECTIONAL and seat_stem not in REDTEAM_SEATS:
        errs.append(f"schema 2: a {obj['stance']} verdict must state p_thesis (0-1)")
    fr = obj.get("fair_value_range")
    if fr is not None:
        if not (isinstance(fr, dict) and all(_is_num(fr.get(k)) for k in ("p25", "p50", "p75"))):
            errs.append("fair_value_range must be null or {p25, p50, p75} numbers")
        elif not fr["p25"] <= fr["p50"] <= fr["p75"]:
            errs.append("fair_value_range must be ascending p25 <= p50 <= p75")
    fm = obj.get("fv_method")
    if fm is not None and not (isinstance(fm, str) and (fm in FV_METHODS or _FV_OTHER.fullmatch(fm))):
        errs.append(f"fv_method must be null or one of {list(FV_METHODS)} or 'other:<snake_case_label>'")
    _str_list(obj, "evidence", errs)
    _str_list(obj, "risks", errs)
    ov = obj.get("overlay")
    if ov is not None:
        if not isinstance(ov, dict):
            errs.append("overlay must be null or an object")
        elif ov.get("kind") not in OVERLAY_ADJUSTMENTS:
            errs.append(f"overlay.kind must be one of {sorted(OVERLAY_ADJUSTMENTS)}")
        elif ov.get("adjustment") not in OVERLAY_ADJUSTMENTS[ov["kind"]]:
            errs.append(f"overlay.adjustment must be one of {list(OVERLAY_ADJUSTMENTS[ov['kind']])}")
    ex = obj.get("expression")
    if ex is not None and ex not in EXPRESSIONS:
        errs.append(f"expression must be null or one of {list(EXPRESSIONS)}")
    if seat_stem in REDTEAM_SEATS:
        if obj.get("seat") != seat_stem:
            errs.append(f"red-team seat must equal filename stem {seat_stem!r}")
        if obj.get("round") != 2:
            errs.append("red-team round must be 2")
    return errs


def _load_manifest(run_dir):
    p = os.path.join(run_dir, "run_manifest.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            m = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(m, dict) or not isinstance(m.get("schema"), int) or isinstance(m["schema"], bool):
        return None
    return m


def _legacy(run_dir):
    return {"status": "legacy-skipped", "run_dir": run_dir}


def _roster(manifest):
    r = manifest.get("roster") or {}
    return (list(r.get("voting") or []), list(r.get("overlays") or []), list(r.get("redteam") or []))


def _parse_report(text, stem):
    """-> (obj|None, errors) for one report's text."""
    obj, err = extract_verdict(text)
    return obj, [err] if err else (validate_verdict(obj, stem) if obj else [])


def _read_reports(run_dir):
    """{stem: (obj|None, errors)} for every reports/*.md."""
    out = {}
    for path in sorted(glob.glob(os.path.join(run_dir, "reports", "*.md"))):
        stem = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8", errors="replace") as fh:
            out[stem] = _parse_report(fh.read(), stem)
    return out


# Per-seat checks, shared by lint_run (the whole run) and lint_report (one seat, for the stop gate).
def _fv_method_error(obj, errs):
    """Strict run: a round-1 voting seat that gives a fair value names its method (one method, one vote)."""
    if obj and not errs and obj.get("round") == 1 and obj.get("fv_method") is None \
            and (obj.get("fair_value") is not None or obj.get("fair_value_range")):
        return "strict run: a voting seat with a fair value must set fv_method"
    return None


def _isolation_hits(run_dir, stem, roster, manifest):
    """Round-1 isolation hits in a voting seat's report: it never reads the house view, draft or other seats."""
    path = os.path.join(run_dir, "reports", stem + ".md")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8", errors="replace") as fh:
        return isolation_violations(stem, fh.read(), roster,
                                    book_is_subject=manifest.get("request_type") == "portfolio-action")


def _isolation_message(stem, h):
    return f"round-1 isolation: {stem} references {h['pattern']}: {h['excerpt']}"


def _fact_cite_warning(obj, stem):
    """Tool-built digest: a round-1 voting seat's evidence should cite its fact ids."""
    if obj and obj.get("round") == 1 and not any(_FACT_CITE.search(str(e)) for e in obj.get("evidence") or []):
        return f"{stem}: evidence cites no digest fact id ([F-xxxxxxxx] from SHARED_DIGEST.md)"
    return None


def lint_report(run_dir, stem, strict=None):
    """Lint one seat's report the way lint_run does, for the in-loop stop gate.

    -> {seat, status: ok|invalid|missing, errors, warnings, isolation, strict}. `errors` are the ones a
    seat can fix in its own report (contract, fv_method); round-1 isolation hits are returned apart and
    are never sent back to the seat (deleting the mention would hide the breach, not undo it)."""
    strict = is_strict_run(run_dir) if strict is None else bool(strict)
    manifest = _load_manifest(run_dir) or {}
    voting, overlays, redteam = _roster(manifest)
    res = {"seat": stem, "status": "ok", "errors": [], "warnings": [], "isolation": [], "strict": strict}
    path = os.path.join(run_dir, "reports", stem + ".md")
    if not os.path.isfile(path):
        res.update(status="missing", errors=[f"no report at reports/{stem}.md"])
        return res
    with open(path, encoding="utf-8", errors="replace") as fh:
        obj, errs = _parse_report(fh.read(), stem)
    errs = list(errs)
    if stem in voting:
        if strict:
            e = _fv_method_error(obj, errs)
            if e:
                errs.append(e)
            res["isolation"] = [_isolation_message(stem, h)
                                for h in _isolation_hits(run_dir, stem, voting + overlays + redteam, manifest)]
        if os.path.isfile(os.path.join(run_dir, "digest_facts.json")):
            w = _fact_cite_warning(obj, stem)
            if w:
                res["warnings"].append(w)
    res["errors"] = errs
    res["status"] = "invalid" if errs else "ok"
    return res


def _core_seats(manifest):
    """Quorum core set: roster.core from the manifest when it is a non-empty list, else the legacy six."""
    core = (manifest.get("roster") or {}).get("core")
    if isinstance(core, list) and core and all(isinstance(c, str) for c in core):
        return list(core), True
    return list(CORE_SIX), False


def lint_run(run_dir, strict=None):
    """Lint one run folder. strict=None -> auto (folder date after STRICT_FROM); True/False forces it."""
    strict = is_strict_run(run_dir) if strict is None else bool(strict)
    manifest = _load_manifest(run_dir)
    if manifest is None:
        if strict and not os.path.isfile(os.path.join(run_dir, "run_manifest.json")) \
                and os.path.isdir(os.path.join(run_dir, "reports")):
            msg = "no run_manifest.json"
            return {"status": "invalid", "run_dir": run_dir, "errors": [msg],
                    "error_details": [{"kind": "no_manifest", "message": msg}]}
        if strict and (_run_date(run_dir) or "") > MODELS_FROM and os.path.isdir(os.path.join(run_dir, "reports")):
            msg = "run_manifest.json is not the scaffold's (unreadable, or no integer schema): use tools/run_scaffold.py"
            return {"status": "invalid", "run_dir": run_dir, "errors": [msg],
                    "error_details": [{"kind": "bad_manifest", "message": msg}]}
        return _legacy(run_dir)
    voting, overlays, redteam = _roster(manifest)
    roster = voting + overlays + redteam
    mode = manifest.get("mode", "committee")
    reports = _read_reports(run_dir)
    seats, warnings, errors, details = {}, [], [], []

    def err(kind, message, **extra):
        errors.append(message)
        details.append(dict({"kind": kind, "message": message}, **extra))

    def leak(message):
        (err("digest_leak", message) if strict else warnings.append(message))
    for stem, (_obj, errs) in reports.items():
        seats[stem] = {"status": "invalid" if errs else "ok", "errors": errs}
    for stem in roster:
        if stem not in reports:
            seats[stem] = {"status": "missing", "errors": []}
    if roster:
        for stem in reports:
            if stem not in roster:
                warnings.append(f"unlisted seat: {stem}")

    if strict:
        for stem in voting:   # one method, one vote: a voting seat that gives a fair value names its method
            e = _fv_method_error(reports.get(stem, (None, []))[0], seats[stem]["errors"])
            if e:
                seats[stem]["errors"].append(e)
                seats[stem]["status"] = "invalid"
        for stem in voting:   # round-1 isolation: a voting seat never reads the house view, draft or other seats
            for h in _isolation_hits(run_dir, stem, roster, manifest):
                err("round1_isolation", _isolation_message(stem, h),
                    seat=stem, pattern=h["pattern"], excerpt=h["excerpt"])
        if manifest.get("profile") == "deep" and mode == "simulated":
            err("deep_simulated", "profile deep cannot be a simulated run: a deep run is a real committee "
                "(use --profile standard --mode simulated)")

        if (_run_date(run_dir) or "") > MODELS_FROM:
            import models
            log_errs, log_warns = models.check_log(run_dir)
            for e in log_errs:
                err("models_log", e)
            warnings += log_warns

    quorum = True
    if voting:
        valid_voting = sum(1 for s in voting if seats[s]["status"] == "ok")
        core, from_manifest = _core_seats(manifest)
        if from_manifest:
            core_ok = all(seats.get(s, {}).get("status") == "ok" for s in core)
        else:
            core_ok = all(seats[s]["status"] == "ok" for s in core if s in roster)
        quorum = core_ok and valid_voting / len(voting) >= QUORUM_RATIO

    digest = os.path.join(run_dir, "SHARED_DIGEST.md")
    if os.path.isfile(digest):
        with open(digest, encoding="utf-8", errors="replace") as fh:
            dtxt = fh.read()
        hits = sorted(set(m.group(0) for m in _DIGEST_BAD.finditer(dtxt)))
        if hits:
            leak("digest is not facts-only: " + ", ".join(hits))
        anchors = sorted(set(m.group(0).lower() for m in _DIGEST_ANCHOR.finditer(dtxt)))
        if anchors:
            leak("digest carries a street anchor (move it to HOUSE_VIEW.md): " + ", ".join(anchors))

    if os.path.isfile(os.path.join(run_dir, "digest_facts.json")):   # tool-built digest: evidence should cite its ids
        for stem in voting:
            w = _fact_cite_warning(reports.get(stem, (None, []))[0], stem)
            if w:
                warnings.append(w)

    thesis = os.path.join(run_dir, "THESIS.md")
    if os.path.isfile(thesis):
        with open(thesis, encoding="utf-8", errors="replace") as fh:
            ttxt = fh.read()
        if mode == "simulated" and "simulated" not in ttxt.lower():
            errors.append("simulated run: THESIS.md never says simulated")
        if mode == "simulated" and strict:
            for d in simulated_presentation_errors(run_dir):
                err(d["kind"], f"simulated run: THESIS.md {d['pattern']}: {d['excerpt']}",
                    pattern=d["pattern"], excerpt=d["excerpt"])
        if manifest.get("schema", 1) >= 2:   # template sections required from manifest schema 2
            heads = " \n".join(ln for ln in ttxt.splitlines() if ln.startswith("#")).lower()
            missing = [x for x in THESIS_SECTIONS if x.lower() not in heads]
            if missing:
                msg = "THESIS.md is missing template section(s): " + ", ".join(missing)
                (err("thesis_sections", msg) if strict else warnings.append(msg))

    any_invalid = any(v["status"] == "invalid" for v in seats.values())
    any_missing = any(v["status"] == "missing" for v in seats.values())
    if any_invalid or errors:
        status = "invalid"
    elif not quorum or any_missing:
        status = "degraded"
    else:
        status = "ok"
    res = {"status": status, "mode": mode, "seats": seats, "warnings": warnings, "quorum": quorum}
    if errors:
        res["errors"] = errors
    if details:
        res["error_details"] = details
    if strict:
        res["strict"] = True
    return res


def _row(stem, obj):
    ov = obj.get("overlay") or {}
    fr = obj.get("fair_value_range") or {}
    return {"seat": stem, "round": obj.get("round"), "stance": obj.get("stance"),
            "conviction": obj.get("conviction"), "summary": " ".join(str(obj.get("summary", "")).split()),
            "overlay": ov.get("adjustment"), "expression": obj.get("expression"),
            "p_thesis": obj.get("p_thesis"), "currency": obj.get("currency"),
            "fair_value": fr.get("p50", obj.get("fair_value")), "fv_method": obj.get("fv_method"),
            "fair_value_lo": fr.get("p25"), "fair_value_hi": fr.get("p75"),
            "sizing_pct_nav": obj.get("sizing_pct_nav")}


def _quartiles(xs):
    """{n, median, p25, p75} by linear interpolation, or None for an empty list."""
    xs = sorted(float(x) for x in xs)
    if not xs:
        return None

    def q(f):
        pos = f * (len(xs) - 1)
        lo = int(pos)
        hi = min(lo + 1, len(xs) - 1)
        return round(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo), 4)
    return {"n": len(xs), "median": q(0.5), "p25": q(0.25), "p75": q(0.75)}


def _dedupe_methods(rows, order):
    """One method, one vote. Among rows with a fair value, a row whose fv_method matches an already
    kept row (same currency) and whose fair value is within FV_DUP_TOL of it is dropped. Rows without
    fv_method are never dropped. Roster order decides which is kept. -> (kept, dropped)"""
    rank = {s: i for i, s in enumerate(order)}
    cand = sorted((r for r in rows if r.get("fair_value") is not None),
                  key=lambda r: rank.get(r["seat"], len(rank)))
    kept, dropped = [], []
    for r in cand:
        twin = next((k for k in kept if r.get("fv_method") and k.get("fv_method") == r["fv_method"]
                     and k.get("currency") == r.get("currency")
                     and abs(r["fair_value"] - k["fair_value"]) <= FV_DUP_TOL * abs(k["fair_value"])), None)
        if twin:
            dropped.append({"seat": r["seat"], "same_as": twin["seat"], "fv_method": r["fv_method"]})
        else:
            kept.append(r)
    return kept, dropped


def _model_families(voting, manifest):
    """(count, note|None): distinct model families among the voting seats, from roster.models."""
    models = ((manifest or {}).get("roster") or {}).get("models")
    if not isinstance(models, dict) or not models:
        return 1, "all seats one model family"
    fams = set()
    for r in voting:
        name = models.get(r["seat"])
        m = re.match(r"[a-z]+", str(name or "").lower())
        fams.add(m.group(0) if m else "unspecified")
    return max(len(fams), 1), ("some voting seats have no roster.models entry" if "unspecified" in fams else None)


def dispersion(voting, manifest=None):
    """Median and inter-quartile range of the round-1 voting seats' probabilities and fair values.

    p_outperform puts every seat on one axis: a LONG seat's p_thesis is P(the name beats the
    benchmark); an AVOID/SHORT seat's p_thesis is P(it does not), so it enters as 1 - p.
    Fair values are pooled only within the most common currency, and two seats that share an
    fv_method with central fair values within 1% count once (the first by roster order). This is a
    statement of how much the seats disagree, not a blended price target: the football field still
    shows each method."""
    ps = []
    for r in voting:
        p = r.get("p_thesis")
        if p is None:
            continue
        ps.append(p if r["stance"] == "LONG" else 1 - p if r["stance"] in ("AVOID", "SHORT") else p)
    out = {"p_outperform": _quartiles(ps)}
    order = list(((manifest or {}).get("roster") or {}).get("voting") or [])
    kept, dropped = _dedupe_methods(voting, order)
    ccys = [r["currency"] for r in kept if r.get("currency")]
    methods = []
    if ccys:
        ccy = max(sorted(set(ccys)), key=ccys.count)
        pool = [r for r in kept if r.get("currency") == ccy]
        fv = _quartiles([r["fair_value"] for r in pool])
        methods = [r.get("fv_method") or "unspecified" for r in pool]
        notes = [f"{r['seat']}: no fv_method (counted as unspecified)" for r in pool if not r.get("fv_method")]
        out["fair_value"] = dict(fv, currency=ccy, excluded_other_currency=len(ccys) - fv["n"],
                                 duplicates_dropped=dropped, distinct_methods=len(set(methods)), notes=notes)
    else:
        out["fair_value"] = None
    fams, fam_note = _model_families(voting, manifest)
    out["effective_n"] = {"voting_seats": len(voting), "distinct_fv_methods": len(set(methods)),
                          "model_families": fams}
    if fam_note:
        out["effective_n"]["notes"] = [fam_note]
    out["independence_note"] = (
        f"{len(voting)} voting seat(s) drawn from one model: their errors are correlated, so read this as "
        "roughly one to three independent views, not as a vote count")
    return out


def _md_row(r):
    one = r["summary"].replace("|", "/")
    extra = [x for x in (r["overlay"], r["expression"]) if x]
    if extra:
        one = f"[{', '.join(extra)}] {one}"
    return f"| {r['seat']} | {r['stance']} | {r['conviction']} | {one} |"


def _is_red(r):
    return r["seat"].startswith("redteam-")


def tally_run(run_dir):
    manifest = _load_manifest(run_dir)
    if manifest is None:
        return _legacy(run_dir)
    mode = manifest.get("mode", "committee")
    rows = []
    for stem, (obj, errs) in _read_reports(run_dir).items():
        if obj is not None and not errs:
            rows.append(_row(stem, obj))
    voting_all = [r for r in rows if r["round"] == 1 and r["seat"] not in NON_VOTING and not _is_red(r)]
    no_edge = [r["seat"] for r in voting_all if r["stance"] == "NO_EDGE"]
    voting = [r for r in voting_all if r["stance"] != "NO_EDGE"]
    others = [r for r in rows if r not in voting and r["seat"] not in no_edge]
    ordered = voting + [r for r in others if not _is_red(r)] + [r for r in others if _is_red(r)]
    table = ["| agent | stance | conviction | one-liner |", "|---|---|---|---|"]
    table += [_md_row(r) for r in ordered]
    out = {"status": "ok", "mode": mode, "rows": rows, "no_edge": no_edge}
    if mode == "simulated":
        label = "simulated: no vote tally"
        out.update({"tally": None, "label": label, "markdown": "\n".join(table + ["", label])})
        return out
    counts, conv = {}, {}
    for r in voting:
        counts[r["stance"]] = counts.get(r["stance"], 0) + 1
        conv.setdefault(r["stance"], []).append(r["conviction"])
    long_n = counts.get("LONG", 0)
    against = counts.get("AVOID", 0) + counts.get("SHORT", 0)
    total = long_n + against
    split = bool(long_n and against and min(long_n, against) / total >= SPLIT_SHARE)
    out.update({"tally": counts, "directional": {"long": long_n, "against": against},
                "split_flag": split,
                "mean_conviction": {k: round(sum(v) / len(v), 2) for k, v in conv.items()}})
    line = "Tally: " + (", ".join(f"{k} {v}" for k, v in counts.items()) or "no voting seats")
    line += f" | directional {long_n} long vs {against} against" + (" | SPLIT" if split else "")
    if no_edge:
        line += f" | NO_EDGE (not counted): {', '.join(no_edge)}"
    disp = dispersion(voting, manifest)
    out["effective_n"] = disp.pop("effective_n")
    out["dispersion"] = disp
    extra = []
    po, fv = disp["p_outperform"], disp["fair_value"]
    if po:
        extra.append(f"Median P(outperform) {po['median']:.2f} (IQR {po['p25']:.2f}-{po['p75']:.2f}, n={po['n']})")
    if fv:
        extra.append(f"Median fair value {fv['median']:g} {fv['currency']} (IQR {fv['p25']:g}-{fv['p75']:g}, n={fv['n']})")
    en = out["effective_n"]
    extra.append(f"Effective n: {en['voting_seats']} voting seats, {en['distinct_fv_methods']} distinct "
                 f"fair-value methods, {en['model_families']} model famil{'y' if en['model_families'] == 1 else 'ies'}.")
    extra.append(disp["independence_note"][0].upper() + disp["independence_note"][1:] + ".")
    out["markdown"] = "\n".join(table + ["", line, ""] + extra)
    return out


def main():
    from common import jprint   # numpy-backed; imported here so the stop-gate hook (lint_report) needs only the stdlib
    ap = argparse.ArgumentParser(description="Lint seat verdicts and build vote tallies.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("lint")
    pl.add_argument("run_dir")
    pl.add_argument("--strict", action="store_true")
    pr = sub.add_parser("lint-report", help="one seat's report, as the stop gate checks it")
    pr.add_argument("report", help="theses/<run>/reports/<stem>.md")
    pt = sub.add_parser("tally")
    pt.add_argument("run_dir")
    pt.add_argument("--write", action="store_true")
    a = ap.parse_args()
    if a.cmd == "lint-report":
        rep = os.path.abspath(a.report)
        res = lint_report(os.path.dirname(os.path.dirname(rep)), os.path.splitext(os.path.basename(rep))[0])
        jprint(res)
        if res["status"] != "ok":
            raise SystemExit(1)
    elif a.cmd == "lint":
        res = lint_run(a.run_dir)
        jprint(res)
        if a.strict and res["status"] not in ("ok", "legacy-skipped"):
            raise SystemExit(1)
    else:
        res = tally_run(a.run_dir)
        if a.write and res["status"] != "legacy-skipped":
            with open(os.path.join(a.run_dir, "verdicts.json"), "w", encoding="utf-8") as fh:
                json.dump(res, fh, indent=2)
                fh.write("\n")
        jprint(res)


if __name__ == "__main__":
    from common import main_guard
    main_guard(main)
