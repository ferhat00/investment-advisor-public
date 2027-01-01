"""Score the committee's own DECISION_LOG calls against subsequent price action.

Parses decision entries ('### DEC-nnn' / '### DEC-YYYYMMDD-HHMMSS' headers + the
machine-readable '- Ticker(s): / - Ref-price: / - Stance: / - Review-by: / - Outcome:
/ - Link:' block, plus the optional v2 lines Horizon-days / Benchmark / Trigger / Kill /
Run-mode / Seats; a legacy entry with no Review-by line is read from its 'Review by' line)
from the frozen legacy DECISION_LOG.md plus one-file-per-entry
decisions/*.md beside it (see tools/decision_log.py),
fetches price history from the entry date per single-ticker entry, and classifies each
call directionally at min(asof, entry date + Horizon-days), with excess return vs a
benchmark (default SPY); an FX pair moves the way the call is long it (fx_side: a long-yen call
on JPY=X gains when USD/JPY falls). Consumers: CIO review-sweep, trade-historian. Directional price
move is a WEAK proxy for decision quality -- a review prompt, not a verdict
(cf. Brier-style calibration lit: grade the process, not one price path).

This module also owns the shared v2 parser (`parse_machine_v2`) and the Outcome
vocabulary used by decision_log.py (check) and decision_review.py (sweep / close).

CLI:
  python decision_scoring.py [--log ../DECISION_LOG.md] [--asof YYYY-MM-DD]
  python decision_scoring.py entry DEC-714 [--log ../DECISION_LOG.md]
  python decision_scoring.py entry DEC-20261007-143205   # entry from decisions/
"""
import argparse
import datetime
import os
import re
import numpy as np
import pandas as pd
from common import (fx_pair, jprint, rnd, safe, traded_history, yf_history, quote_units, main_guard,
                    venue_suffix, yahoo_symbol)
from vocab import (DECISION_TOKENS, INFO, LEGACY_STANCE_ALIASES, LEGACY_STANCE_PREFIXES, LONGISH, SEAT_STANCES,
                   SHORTISH, is_plausible_ticker)

# Decision id: new UTC-timestamp form is tried FIRST so DEC-20261007-143205 is never
# truncated to the legacy-looking DEC-20261007; legacy ids are DEC-NNN (3+ digits).
DEC_ID_RE = r"DEC-\d{8}-\d{6}|DEC-\d{3,}"
_HEADER = re.compile(r"^###\s+(" + DEC_ID_RE + r")\s+[—–-]+\s+(\d{4}-\d{2}-\d{2})\s+[—–-]+\s+(.*)$")
_FIELD = re.compile(r"^-\s+(Ticker\(s\)|Ref-price|Stance|Review-by|Outcome|Link):\s*(.*)$")
# Some legacy entries (DEC-701, DEC-702, DEC-740) write their review date only as 'Review by'. Most carry
# both spellings, the machine 'Review-by' line and a prose 'Review by' line with its own wording, so the
# prose spelling is read only for an entry with no 'Review-by' line at all, wherever either line sits.
_REVIEW_BY_PROSE = re.compile(r"^-\s+Review by:\s*(.*)$")
_V2_FIELD = re.compile(r"^-\s+(Horizon-days|Benchmark|Trigger|Kill|Run-mode|Seats"
                       r"|P-thesis|P-fill|P-baseline|Scenarios|Fair-value|User-prior|Model|Prompt-SHA|Edge|Source|Forecast|Hold-size|Re-underwrite):\s*(.*)$")
_HOLD_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*%\s*NAV\b")
_FORECAST_RESULT = re.compile(r"^-\s+Forecast-result:\s*(.*)$")
_NUM = re.compile(r"([0-9][\d,]*(?:\.\d+)?)")
_STANCE_TOK = re.compile(r"[A-Z][A-Z\-]*")
_STANCE_TWO = re.compile(r"([A-Z][A-Z\-]*)(?:[\s*_`]+([A-Z][A-Z\-]*))?")
_LEG_HEAD = re.compile(r"\s*[*_`]*([A-Za-z0-9^][A-Za-z0-9.\-=^]*)[*_`]*\s+(\S.*)$", re.S)

# stance token -> directional expectation ('right' if...)
# (sets live in vocab.py; legacy aliases ACCUMULATE/REDUCE/NO-EDGE are named there)
_LONGISH = set(LONGISH)     # right if price up
_SHORTISH = set(SHORTISH)   # right if down/flat (<+2%)
_INFO = set(INFO)           # informational only

_FLAT_PCT = 2.0  # <+2% counts as flat -> 'right' for the short-ish stances
_REF_DRIFT_PCT = 5.0   # Ref-price vs entry-date close beyond this -> flag
MIN_N = 10             # below this many graded calls a hit rate is not reported
DEFAULT_BENCHMARK = "SPY"

# --- v2 machine lines ---------------------------------------------------------
RUN_MODES = ("committee", "simulated", "none")
# G-14a: what kind of edge a call claims, and where the idea came from. `behavioral` is accepted and stored as `behavioural`.
EDGE_TYPES = ("informational", "analytical", "behavioural", "structural", "none")
SOURCES = ("user-prompt", "screen", "watch-trigger", "holding-review")
_EDGE_ALIASES = {"behavioral": "behavioural"}
# G-10: faster calibration evidence. `- Forecast: F1 | P 0.55 | by 2027-12-15 | <observable>`, one to three per entry.
# An observable `excess > 0` / `excess < 0` is machine-resolved (GBP excess of the entry's single ticker over its
# Benchmark from the entry date to `by`); anything else is an `event`, resolved by hand with a
# `- Forecast-result: F1 | yes | 2027-02-21 | <note>` line.
MAX_FORECASTS = 3
FORECAST_MAX_DAYS = 365
_FORECAST_ID = re.compile(r"F\d+")
_FORECAST_P = re.compile(r"P\s*[ =]\s*([0-9]*\.?[0-9]+)")
_FORECAST_EXCESS = re.compile(r"excess\s*([<>])\s*0")


def parse_forecast(val):
    """'F1 | P 0.55 | by 2027-12-15 | <observable>' -> ({id, p, by, observable, kind, op}, None) or (None, error)."""
    parts = [x.strip() for x in val.split("|", 3)]
    if len(parts) != 4 or not all(parts):
        return None, f"Forecast must be 'F<n> | P <0-1> | by YYYY-MM-DD | <observable>'; got {val!r}"
    fid, pp, by, obs = parts
    if not _FORECAST_ID.fullmatch(fid):
        return None, f"Forecast id must be F<digits>; got {fid!r}"
    pm = _FORECAST_P.fullmatch(pp)
    p = float(pm.group(1)) if pm else None
    if p is None or not 0.0 <= p <= 1.0:
        return None, f"Forecast P must be 'P <0-1>'; got {pp!r}"
    bm = re.fullmatch(r"by\s+(\d{4}-\d{2}-\d{2})", by)
    try:
        if not bm:
            raise ValueError
        datetime.date.fromisoformat(bm.group(1))
    except ValueError:
        return None, f"Forecast by must be 'by YYYY-MM-DD'; got {by!r}"
    xm = _FORECAST_EXCESS.fullmatch(obs)
    d = {"id": fid, "p": p, "by": bm.group(1), "observable": obs,
         "kind": "excess" if xm else "event", "op": xm.group(1) if xm else None}
    return d, None


def parse_forecast_result(val):
    """'F1 | yes | 2027-02-21 | <note>' -> ({id, hit, date, note}, None) or (None, error); the note is optional."""
    parts = [x.strip() for x in val.split("|", 3)]
    if len(parts) < 3:
        return None, f"Forecast-result must be 'F<n> | yes|no | YYYY-MM-DD [| note]'; got {val!r}"
    fid, ans, day = parts[:3]
    if not _FORECAST_ID.fullmatch(fid):
        return None, f"Forecast-result id must be F<digits>; got {fid!r}"
    if ans.lower() not in ("yes", "no"):
        return None, f"Forecast-result outcome must be yes or no; got {ans!r}"
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        return None, f"Forecast-result date must be YYYY-MM-DD; got {day!r}"
    return {"id": fid, "hit": ans.lower() == "yes", "date": day, "note": parts[3] if len(parts) > 3 else ""}, None


def norm_edge(val):
    """Lower-cased Edge token with the `behavioral` alias folded to `behavioural` (not validated)."""
    v = str(val or "").strip().lower()
    return _EDGE_ALIASES.get(v, v)


def norm_source(val):
    return str(val or "").strip().lower()


# Allowed Outcome starts. 'superseded' is written 'superseded:<DEC id>'.
OUTCOME_TOKENS = ("open", "triggered", "killed", "expired", "closed-right", "closed-wrong",
                  "declined")
_OUTCOME_RE = re.compile(
    r"^(?:(" + "|".join(re.escape(t) for t in OUTCOME_TOKENS) + r")(?![A-Za-z0-9_\-])"
    r"|superseded:(?:" + DEC_ID_RE + r")(?![A-Za-z0-9_\-]))")
# outcome words that retire an entry from the open mark-to-market hit rate
_STATE_RE = re.compile(r"^(killed|triggered|closed-right|closed-wrong|superseded|declined)(?![A-Za-z0-9_\-])", re.I)
_PRICE_LINE = re.compile(
    r"^(?P<ticker>[A-Za-z0-9][A-Za-z0-9.\-=^]*)\s+(?P<series>close|weekly-close)\s*"
    r"(?P<op><=|>=|<|>)\s*(?P<level>[0-9][\d,]*(?:\.\d+)?)\s+(?P<ccy>[A-Za-z]{3})"
    r"(?:\s*->\s*(?P<token>\S+))?\s*$")
_REQ_TOKEN = re.compile(r"[A-Za-z0-9_.\-]+")
# `- Model: claude-opus-5-5` / `none`; `- Prompt-SHA: <7-64 lowercase hex>` / `none` (tools/prompt_version.py)
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_SEAT_ITEM = re.compile(r"^([A-Za-z0-9][A-Za-z0-9\-]*)=([A-Z_]+):(\d+(?:\.\d+)?)$")
_BENCH_RE = re.compile(r"^[A-Za-z0-9^][A-Za-z0-9.\-=^]*$")
# v3 probability lines (scored by tools/scorecard.py with proper scoring rules):
#   - P-thesis: 0.55
#   - Scenarios: bull 171 (0.25) | base 128 (0.45) | bear 87 (0.30) EUR
#   - Fair-value: 108 / 126 / 147 EUR          (p25 / p50 / p75)
#   - User-prior: <what the user asked or leaned, verbatim-ish; for sycophancy audit>
SCENARIO_NAMES = ("bull", "base", "bear")
_SCEN_ITEM = re.compile(r"^(?P<name>[A-Za-z][A-Za-z\-]*)\s+(?P<target>[0-9][\d,]*(?:\.\d+)?)\s*"
                        r"\(\s*(?P<p>0?\.\d+|[01](?:\.0+)?)\s*\)$")
_FV_LINE = re.compile(r"^(?P<a>[0-9][\d,]*(?:\.\d+)?)\s*/\s*(?P<b>[0-9][\d,]*(?:\.\d+)?)\s*/\s*"
                      r"(?P<c>[0-9][\d,]*(?:\.\d+)?)\s+(?P<ccy>[A-Za-z]{3})$")
P_SUM_TOL = 0.01

# From this decision id on, `P-thesis` means ONE uniform event: P(the name's GBP total return beats the
# entry's Benchmark over the 365 days from the entry date) -- for AVOID/SELL/EXIT/TRIM/PASS-type
# stances, P(it underperforms): always "the call's direction is right over 12 months", resolved at
# day 365 whatever Horizon-days says. Earlier entries keep the horizon-resolved meaning.
# Same value as decision_log.SEMANTIC_FROM / MACHINE_V3_FROM (asserted in tests).
P12M_FROM = "DEC-20261116-000000"
P12M_DAYS = 365
# `P-fill`: P(at least one price Trigger fires within FILL_WINDOW_DAYS of the entry date).
FILL_WINDOW_DAYS = 90
# `P-baseline`: a single-shot model forecast of the same 12-month event as P-thesis.
_NEW_ID_ONLY = re.compile(r"^DEC-\d{8}-\d{6}$")


def p_thesis_basis(dec_id):
    """'12m' for timestamp ids at/after P12M_FROM, else 'horizon' (legacy ids are always 'horizon')."""
    return "12m" if _NEW_ID_ONLY.match(dec_id or "") and dec_id >= P12M_FROM else "horizon"


def _f(x):
    return float(str(x).replace(",", ""))


def parse_scenarios(val):
    """'bull 171 (0.25) | base 128 (0.45) | bear 87 (0.30) EUR' -> ([{name,target,p}], ccy, errors)."""
    errs = []
    m = re.match(r"^(.*\S)\s+([A-Za-z]{3})$", val.strip())
    if not m:
        return [], None, [f"Scenarios needs a trailing currency code; got {val!r}"]
    body, ccy = m.group(1), m.group(2)
    rows = []
    for item in [x.strip() for x in body.split("|") if x.strip()]:
        sm = _SCEN_ITEM.match(item)
        if not sm:
            errs.append(f"Scenarios item {item!r} is not '<name> <target> (<p>)'")
            continue
        name = sm.group("name").lower()
        if name in {r["name"] for r in rows}:
            errs.append(f"Scenarios has duplicate {name!r}")
            continue
        rows.append({"name": name, "target": _f(sm.group("target")), "p": float(sm.group("p"))})
    if not errs:
        if len(rows) < 2:
            errs.append("Scenarios needs at least two scenarios")
        tot = sum(r["p"] for r in rows)
        if abs(tot - 1.0) > P_SUM_TOL:
            errs.append(f"Scenarios probabilities sum to {tot:.3f}, not 1 (+/-{P_SUM_TOL})")
    return rows, ccy, errs


_OPS = {"<=": lambda a, b: a <= b, "<": lambda a, b: a < b,
        ">=": lambda a, b: a >= b, ">": lambda a, b: a > b}


def outcome_valid(text):
    """True when an Outcome value starts with an allowed token (free text may follow)."""
    return bool(_OUTCOME_RE.match((text or "").strip()))


def outcome_state(text):
    """'killed'/'triggered'/'closed-right'/'closed-wrong'/'superseded'/'declined' (also the legacy
    'superseded by ...' prose) if the Outcome says so, else None."""
    m = _STATE_RE.match((text or "").strip())
    return m.group(1).lower() if m else None


def _parse_price_line(raw, allow_token):
    """-> (dict, error). 'event: <text>' lines are never auto-evaluated; an ISO date inside the
    text ('event: Q1 FY27 print 2027-02-25, orders at or above 4bn EUR') is the check-by date the
    digest uses to raise a "gate check due" item once the event has passed."""
    raw = raw.strip()
    if raw.lower().startswith("event:"):
        txt = raw[6:].strip()
        if not txt:
            return None, f"empty event line: {raw!r}"
        dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", txt)   # optional check-by date: 'event: Q1 print 2027-02-25 ...'
        date = None
        if dm:
            try:
                date = datetime.date.fromisoformat(dm.group(1)).isoformat()
            except ValueError:
                return None, f"event line has an invalid date {dm.group(1)!r}: {raw!r}"
        return {"kind": "event", "raw": raw, "text": txt, "date": date}, None
    core, *sfx = [x.strip() for x in raw.split("|")]
    after, requires = None, []
    for part in sfx:   # optional '| after: YYYY-MM-DD' and '| requires: tok1, tok2', any order, once each
        key, _, val = part.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "after" and after is None:
            try:
                after = datetime.date.fromisoformat(val).isoformat() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val) else None
            except ValueError:
                after = None
            if after is None:
                return None, f"after: must be a valid YYYY-MM-DD date; got {val!r}: {raw!r}"
        elif key == "requires" and not requires:
            toks = [t.strip() for t in val.split(",")]
            if not val or not all(_REQ_TOKEN.fullmatch(t) for t in toks):
                return None, f"requires: needs comma-separated tokens [A-Za-z0-9_.-]+; got {val!r}: {raw!r}"
            requires = toks
        else:
            return None, f"unknown or repeated suffix {part!r} (allowed once each: 'after: YYYY-MM-DD', 'requires: tok, tok'): {raw!r}"
    m = _PRICE_LINE.match(core)
    if not m:
        return None, (f"bad grammar {raw!r}; expected '<TICKER> <close|weekly-close> <op> <number> <CCY>"
                      f"{' [-> TOKEN]' if allow_token else ''}[ | after: YYYY-MM-DD][ | requires: tok, tok]' or 'event: <text>'")
    tok = m.group("token")
    if tok is not None:
        if not allow_token:
            return None, f"Kill lines take no '-> TOKEN': {raw!r}"
        if tok not in DECISION_TOKENS:
            return None, f"token {tok!r} not in {'/'.join(DECISION_TOKENS)}: {raw!r}"
    level, ccy = float(m.group("level").replace(",", "")), m.group("ccy")
    return {"kind": "price", "raw": raw, "ticker": m.group("ticker"), "series": m.group("series"),
            "op": m.group("op"), "level": level,
            "ccy": ccy, "token": tok, "after": after, "requires": requires}, None


def parse_machine_v2(entry_text):
    """Parse the optional v2 machine lines of ONE entry (text or list of lines).

    Levels, scenario targets and fair values keep the written units until they meet a price series.

    Returns {horizon_days, benchmark, triggers, kills, run_mode, seats, p_thesis, p_fill, p_baseline,
    scenarios, scenario_ccy, fair_value, user_prior, model, prompt_sha, edge, source, forecasts,
    forecast_results, unparsed, errors, present}.
    forecasts: [{id, p, by, observable, kind: excess|event, op}] (G-10; `- Forecast:` lines, repeatable);
    forecast_results: {id: {hit, date, note}} from `- Forecast-result:` lines (not a v2 line: `present` ignores it).
    edge / source: the lower-cased token (EDGE_TYPES / SOURCES) when the line is present and valid, else None.
    model / prompt_sha: the token or "none" when the line is present and valid, else None.
    p_fill / p_baseline are None when the line is absent (grammar '- P-fill: 0.40', '- P-baseline: 0.55').
    seats = {seat: (stance, conviction)}; triggers/kills = lists of dicts
    ({kind:'price', ticker, series, op, level, ccy, token, after, requires} | {kind:'event', text}).
    A price line may end '| after: YYYY-MM-DD' (evaluation window starts then) and/or
    '| requires: tok1, tok2' (free confirmation tokens, echoed by the watcher, never evaluated).
    unparsed: [{kind: 'trigger'|'kill', raw}], the Trigger / Kill lines this grammar refuses (each also has an
    `errors` item), so the watcher can read or list them instead of losing them.
    `present` is True when at least one v2 line was seen; `errors` lists every malformed line."""
    lines = entry_text.splitlines() if isinstance(entry_text, str) else list(entry_text)
    out = {"horizon_days": None, "benchmark": None, "triggers": [], "kills": [],
           "run_mode": None, "seats": {}, "p_thesis": None, "p_fill": None, "p_baseline": None,
           "scenarios": [], "scenario_ccy": None,
           "fair_value": None, "user_prior": None, "model": None, "prompt_sha": None,
           "edge": None, "source": None, "forecasts": [], "forecast_results": {}, "unparsed": [],
           "hold_size_pct": None, "re_underwrite": None,
           "errors": [], "present": False}
    seen = set()
    for ln in lines:
        fr = _FORECAST_RESULT.match(ln.rstrip("\r\n"))
        if fr:
            d, err = parse_forecast_result(fr.group(1).strip())
            if err:
                out["errors"].append(err)
            elif d["id"] in out["forecast_results"]:
                out["errors"].append(f"duplicate Forecast-result for {d['id']}")
            else:
                out["forecast_results"][d.pop("id")] = d
            continue
        m = _V2_FIELD.match(ln.rstrip("\r\n"))
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        out["present"] = True
        if key in ("Horizon-days", "Benchmark", "Run-mode", "Seats", "P-thesis", "Scenarios",
                   "Fair-value", "User-prior", "P-fill", "P-baseline", "Model", "Prompt-SHA", "Edge", "Source",
                   "Hold-size", "Re-underwrite"):
            if key in seen:
                out["errors"].append(f"duplicate {key} line")
                continue
            seen.add(key)
        if key == "Horizon-days":
            if re.fullmatch(r"\d+", val) and 1 <= int(val) <= 3650:
                out["horizon_days"] = int(val)
            else:
                out["errors"].append(f"Horizon-days must be an integer 1..3650; got {val!r}")
        elif key == "Benchmark":
            if _BENCH_RE.match(val):
                out["benchmark"] = val
            else:
                out["errors"].append(f"Benchmark must be one yahoo symbol; got {val!r}")
        elif key == "Run-mode":
            if val in RUN_MODES:
                out["run_mode"] = val
            else:
                out["errors"].append(f"Run-mode must be one of {'/'.join(RUN_MODES)}; got {val!r}")
        elif key == "Hold-size":
            hm = _HOLD_SIZE.match(val)
            if hm:
                out["hold_size_pct"] = float(hm.group(1))
            else:
                out["errors"].append(f"Hold-size must be '<number>% NAV' (0% NAV = would not buy today); got {val!r}")
        elif key == "Re-underwrite":
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
                out["re_underwrite"] = val
            else:
                out["errors"].append(f"Re-underwrite must be YYYY-MM-DD; got {val!r}")
        elif key == "Model":
            if val == "none" or _MODEL_RE.match(val):
                out["model"] = val
            else:
                out["errors"].append(f"Model must be a model id token or none; got {val!r}")
        elif key == "Edge":
            if norm_edge(val) in EDGE_TYPES:
                out["edge"] = norm_edge(val)
            else:
                out["errors"].append(f"Edge must be exactly one of {'/'.join(EDGE_TYPES)}; got {val!r}")
        elif key == "Source":
            if norm_source(val) in SOURCES:
                out["source"] = norm_source(val)
            else:
                out["errors"].append(f"Source must be exactly one of {'/'.join(SOURCES)}; got {val!r}")
        elif key == "Forecast":
            d, err = parse_forecast(val)
            if err:
                out["errors"].append(err)
            elif any(f["id"] == d["id"] for f in out["forecasts"]):
                out["errors"].append(f"duplicate Forecast id {d['id']}")
            else:
                out["forecasts"].append(d)
        elif key == "Prompt-SHA":
            if val == "none" or _SHA_RE.match(val):
                out["prompt_sha"] = val
            else:
                out["errors"].append(f"Prompt-SHA must be 7-64 lowercase hex chars or none; got {val!r}")
        elif key == "P-thesis":
            try:
                pv = float(val)
            except ValueError:
                pv = None
            if pv is not None and 0.0 <= pv <= 1.0:
                out["p_thesis"] = pv
            else:
                out["errors"].append(f"P-thesis must be a probability 0..1; got {val!r}")
        elif key in ("P-fill", "P-baseline"):
            try:
                pv = float(val)
            except ValueError:
                pv = None
            if pv is not None and 0.0 <= pv <= 1.0:
                out["p_fill" if key == "P-fill" else "p_baseline"] = pv
            else:
                out["errors"].append(f"{key} must be a probability 0..1; got {val!r}")
        elif key == "Scenarios":
            rows, ccy, errs = parse_scenarios(val)
            out["errors"].extend(errs)
            if not errs:
                out["scenarios"] = rows
                out["scenario_ccy"] = ccy
        elif key == "Fair-value":
            fm = _FV_LINE.match(val)
            if not fm:
                out["errors"].append(f"Fair-value must be '<p25> / <p50> / <p75> <CCY>'; got {val!r}")
            else:
                a, b, c = _f(fm.group("a")), _f(fm.group("b")), _f(fm.group("c"))
                if not a <= b <= c:
                    out["errors"].append(f"Fair-value must be ascending p25 <= p50 <= p75; got {val!r}")
                else:
                    ccy = fm.group("ccy")
                    out["fair_value"] = {"p25": a, "p50": b, "p75": c}
                    out["fair_value"]["ccy"] = ccy
        elif key == "User-prior":
            if val:
                out["user_prior"] = val
            else:
                out["errors"].append("User-prior is empty; omit the line or say 'none stated'")
        elif key in ("Trigger", "Kill"):
            d, err = _parse_price_line(val, key == "Trigger")
            if err:
                out["errors"].append(f"{key}: {err}")
                out["unparsed"].append({"kind": key.lower(), "raw": val})
            else:
                out["triggers" if key == "Trigger" else "kills"].append(d)
        else:  # Seats
            for item in [x.strip() for x in val.split(",") if x.strip()]:
                sm = _SEAT_ITEM.match(item)
                if not sm:
                    out["errors"].append(f"Seats item {item!r} is not seat=STANCE:conviction")
                    continue
                st, conv = sm.group(2), float(sm.group(3))
                if st not in SEAT_STANCES:
                    out["errors"].append(f"Seats stance {st!r} not in {'/'.join(SEAT_STANCES)}")
                elif not 0 <= conv <= 10:
                    out["errors"].append(f"Seats conviction for {sm.group(1)} must be 0-10")
                elif sm.group(1) in out["seats"]:
                    out["errors"].append(f"Seats has duplicate seat {sm.group(1)!r}")
                else:
                    out["seats"][sm.group(1)] = (st, conv)
    return out


_CCY_CODES = "USD|EUR|GBP|GBX|GBp|JPY|HKD|AUD|CAD|CHF|KRW|SEK|NOK|DKK|SGD|TWD|INR|BRL|MXN|ZAR|ILS|CNY|NZD|TRY|PLN|SAR"
# A number glued to an exchange suffix after it ('3750.HK', '8035.T', '278A.T') or to letters before it
# ('UST10', '^N225') is part of a ticker, not a price; a currency code glued before it ('CNY88.43') still prices it.
_TICKER_SUFFIX = re.compile(r"[A-Z]*\.[A-Z]{1,3}\b")
_CCY_GLUED = re.compile(r"(?<![A-Za-z])(?:" + _CCY_CODES + r")$")
# The two date forms the log writes: '2026-11-04' and '4 Nov 2026' / '26-Nov'. A currency symbol before the
# number keeps it a price: '$34 Nov close'.
_DATE = re.compile(r"(?<![\d.,$£€¥])(?:\d{4}-\d{2}-\d{2}|\d{1,2}[ -](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)"
                   r"\b(?:[ -]\d{4})?)(?!\d)")
# A currency touching a number makes it a price even when it equals a ticker's code. In '0700 HKD 355.5' the
# currency belongs to the number after it.
_CCY_BEFORE = re.compile(r"(?:[$£€¥]|\b(?:" + _CCY_CODES + r"))\s*$")
_CCY_AFTER = re.compile(r"\s*(?:" + _CCY_CODES + r")\b(?!\s*\d)")


def ccy_matches(ccy, ticker, prices=None):
    """Does the stated unit match the bar unit? Missing London metadata is not a match."""
    q = quote_units(ticker, prices)
    if q is None:
        return False
    if not ccy:
        return True
    if q == "GBp":
        return ccy in ("GBp", "GBX")
    return ccy.upper() == q and ccy not in ("GBp", "GBX")


def in_quote_units(value, ccy, ticker, prices):
    """Restate an old pence figure on a London line the source quotes in pounds.

    The log check used to ask for GBp on every .L line, and merged entries are immutable.
    Do not convert mismatched currencies or guess the units of an unlabelled price series.
    """
    if ccy in ("GBp", "GBX") and venue_suffix(ticker) == "L" and quote_units(ticker, prices) == "GBP":
        return value / 100.0, "GBP"
    return value, ccy


# Currency names a title or Stance line gives the side of an FX call in ('long-yen'); ISO codes stand as written.
_CCY_NAMES = {"YEN": "JPY", "DOLLAR": "USD", "STERLING": "GBP", "POUND": "GBP", "EURO": "EUR", "FRANC": "CHF",
              "YUAN": "CNY", "RENMINBI": "CNY", "WON": "KRW", "RUPEE": "INR"}
# 'long-yen', 'Long JPY Short USD', 'short USD/JPY'. A code glued to a ticker ('long JPY=X') is the ticker, not a side.
_FX_SIDE = re.compile(r"\b(long|short)[\s-]+([A-Za-z]{3,9})(?![\w=.])(?:/([A-Za-z]{3})(?![\w=.]))?", re.I)


def fx_side(e, ticker):
    """How an entry trades an FX pair ticker (common.fx_pair), or None for any other ticker.

    The title and Stance line name the side as long-/short-<currency> ('long-yen', 'Long JPY Short USD',
    'short USD/JPY'). A call long the pair's quote currency, or short its base, holds the inverse pair: a
    long-yen call on JPY=X (USD/JPY) gains when JPY=X falls. With no side named, or both sides, the pair
    is read as Yahoo quotes it, long the base.
    -> {"long", "short", "inverted", "basis": "stated" | "unstated" | "conflicting"}"""
    pair = fx_pair(ticker)
    if not pair:
        return None
    base, quote = pair
    longs, shorts = set(), set()
    for m in _FX_SIDE.finditer(f"{e.get('title') or ''}\n{e.get('stance_raw') or ''}"):
        is_long, ccy = m.group(1).lower() == "long", m.group(2).upper()
        (longs if is_long else shorts).add(_CCY_NAMES.get(ccy, ccy))
        if m.group(3):
            (shorts if is_long else longs).add(m.group(3).upper())
    as_quoted, inverse = base in longs or quote in shorts, quote in longs or base in shorts
    inverted = inverse and not as_quoted
    return {"long": quote if inverted else base, "short": base if inverted else quote, "inverted": inverted,
            "basis": "conflicting" if as_quoted and inverse else "stated" if as_quoted or inverse else "unstated"}


def fx_side_text(ticker, side):
    """One line saying which way a call on an FX pair ticker is scored (fx_side)."""
    how = f"the inverse of {ticker}" if side["inverted"] else f"as {ticker} quotes it"
    why = {"stated": "the side the title or Stance line names",
           "unstated": "no side named in the title or Stance line",
           "conflicting": "the title and Stance line name both sides"}[side["basis"]]
    return f"long {side['long']} / short {side['short']}, {how} ({why})"


def _default_log():
    return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         "..", "DECISION_LOG.md"))


def _parse_lines(lines):
    entries, cur = [], None
    for ln in lines:
        m = _HEADER.match(ln)
        if m:
            cur = {"id": m.group(1), "date": m.group(2), "title": m.group(3).strip()}
            t = re.search(r"\((\w[\w-]*)\)\s*$", cur["title"])
            cur["type"] = t.group(1) if t else None
            entries.append(cur)
            continue
        if cur is None:
            continue
        v2 = _V2_FIELD.match(ln) or _FORECAST_RESULT.match(ln)
        if v2:
            cur.setdefault("_v2_lines", []).append(ln)
            continue
        prose_rb = _REVIEW_BY_PROSE.match(ln)
        if prose_rb:
            cur.setdefault("_review_by_prose", prose_rb.group(1).strip())
            continue
        f_ = _FIELD.match(ln)
        if f_:
            key = {"Ticker(s)": "tickers", "Ref-price": "ref_price_raw", "Stance": "stance_raw",
                   "Review-by": "review_by", "Outcome": "outcome_raw",
                   "Link": "link_raw"}[f_.group(1)]
            val = f_.group(2).strip()
            if key == "link_raw":
                val = val.strip("` ")
            cur.setdefault(key, val)
    for e in entries:
        prose_rb = e.pop("_review_by_prose", None)
        if prose_rb is not None:
            e.setdefault("review_by", prose_rb)
        raw = e.pop("_v2_lines", None)
        if raw:
            e["v2"] = parse_machine_v2(raw)
    return entries


def _parse_file(path):
    with open(path, encoding="utf-8") as f:
        return _parse_lines(f.read().splitlines())


def _parse_decision_dir(ddir):
    entries = []
    if ddir and os.path.isdir(ddir):
        for fn in sorted(os.listdir(ddir)):
            if fn.endswith(".md"):
                entries.extend(_parse_file(os.path.join(ddir, fn)))
    return sorted(entries, key=lambda e: e["id"], reverse=True)


def _sibling_decisions(log):
    return os.path.join(os.path.dirname(os.path.abspath(log)), "decisions")


def parse_log(path):
    """Decision entries -> list of entry dicts (raw machine-readable fields).

    Order: entries from decisions/*.md beside the log (new timestamp ids), sorted
    newest-first by id, THEN the legacy DECISION_LOG.md entries in file order.
    So entries[0] is always the newest decision, and legacy duplicate-id /
    position semantics are unchanged."""
    legacy = _parse_file(path)
    return _parse_decision_dir(_sibling_decisions(path)) + legacy


def load_entries(log, ddir):
    """Keep every legacy block; deduplicate entries from decision files by id.

    As in parse_log, the archive comes with its sibling decisions/ directory.
    The explicit directory can add entries but does not replace those already loaded.
    """
    entries = []
    if log and os.path.isfile(log):
        legacy = _parse_file(log)
        sibling = _sibling_decisions(log)
        new = {e["id"]: e for e in _parse_decision_dir(sibling)}
        entries = list(new.values()) + legacy
        if ddir and os.path.normcase(os.path.abspath(ddir)) == os.path.normcase(sibling):
            return entries
    seen = {e["id"] for e in entries}
    for e in _parse_decision_dir(ddir):
        if e["id"] not in seen:
            entries.append(e)
            seen.add(e["id"])
    return entries


def _price_number(s, codes=()):
    dates = [d.span() for d in _DATE.finditer(s)]
    for m in _NUM.finditer(s):
        if _TICKER_SUFFIX.match(s, m.end()) or any(a <= m.start() < b for a, b in dates):
            continue
        head = s[:m.start()]
        if head[-1:].isalpha() and not _CCY_GLUED.search(head):
            continue
        word = m.group(1).rstrip(",") + re.match(r"[A-Z]*", s[m.end():]).group(0)
        if word in codes and not _CCY_BEFORE.search(head) and not _CCY_AFTER.match(s, m.end()):
            continue
        return m
    return None


_PAREN = re.compile(r"\([^)]*\)")
_TICKER = re.compile(r"[A-Z0-9^][A-Z0-9.\-=^]{0,14}")
# A ';' part of a Ticker(s) line that opens with one of these words names tickers kept for comparison, not
# legs of the call.
_COMPARISON = re.compile(r"\s*(?:comparators?|peers?|FX|references?|context|benchmarks?)\b", re.I)
# A scan's call is graded on the names it is on (the owner's choice, 2026-12-31). A screen part after named
# tickers is what the scan looked at (DEC-753, DEC-785); one with no ticker before it is the call's own basket
# (DEC-786, a PASS on what it screened).
_SCREEN = re.compile(r"\s*(?:(?:scan|broader)\s+)?(?:screen|universe)\b", re.I)


def _ticker_tokens(raw):
    """Symbol-shaped tokens of a Ticker(s) line as written, without parenthetical notes, comparison parts and
    a screen part that follows named tickers."""
    out = []
    for part in _PAREN.sub(" ", raw or "").split(";"):
        if _COMPARISON.match(part) or (_SCREEN.match(part) and any(map(is_plausible_ticker, out))):
            continue
        out += [t for t in re.split(r"[,/\s]+", part) if t and _TICKER.fullmatch(t)]
    return out


def split_tickers(raw):
    """-> (symbols, rejected) from a Ticker(s) line: parenthetical notes dropped ('ORCL (peers
    MSFT, NOW)' is ORCL), a ';' part that opens with a comparison label dropped ('9022.T; comparators
    EWJ; FX JPY=X' is 9022.T), a screen part dropped when named tickers come before it ('OKLO, CCJ;
    scan universe SMR' is OKLO, CCJ), IBKR contract symbols mapped (NNND -> 0700.HK), lower-case prose
    ignored. Upper-case tokens that cannot be a symbol (vocab.is_plausible_ticker: 'ISIN',
    'CLUSTER', '2026', ...) go to `rejected` instead of being fetched. The scorer, scorecard,
    decision review, adherence, fill tags and prior context all read the line through this."""
    out, rejected = [], []
    for tok in _ticker_tokens(raw):
        if tok == "BOOK":
            sym = "BOOK"
        elif not is_plausible_ticker(tok):
            if tok not in rejected:
                rejected.append(tok)
            continue
        else:
            sym = yahoo_symbol(tok)
        if sym not in out:
            out.append(sym)
    return out, rejected


def only_ticker(raw):
    """The symbol of a Ticker(s) line that names one listing, else None."""
    out, _ = split_tickers(raw)
    return out[0] if len(out) == 1 else None


def ref_listing(e, sym):
    """The listing an entry on `sym` alone is priced on. The IBKR map names the account's own line ('ASML' is
    ASML.AS, in EUR); a Ref-price in the currency the symbol as written quotes in names that listing instead:
    DEC-709's 'ASML' at '$1,420 USD' is the NASDAQ one."""
    _, units = parse_ref_price(e.get("ref_price_raw"), e.get("tickers"))
    if not units or quote_units(sym) is None or ccy_matches(units, sym):
        return sym
    return next((w for w in _ticker_tokens(e.get("tickers"))
                 if w != sym and yahoo_symbol(w) == sym and ccy_matches(units, w)), sym)


def entry_symbols(e):
    """split_tickers of an entry's Ticker(s) line, a line of one name read as its ref_listing."""
    tickers, rejected = split_tickers(e.get("tickers"))
    if len(tickers) == 1:
        tickers = [ref_listing(e, tickers[0])]
    return tickers, rejected


def parse_ref_price(s, tickers=None):
    """First parseable numeric in a Ref-price string, kept in quote units.
    Handles '$142.50 USD (~$143)', '2745p GBX', '318.4 GBp', '$1,420 USD / €1,180',
    '148.75 JPY per USD', 'KRW 1,250,000', '¥3,850'. Dates and a ticker's digits are skipped, so
    '8035.T ¥41,230' is 41230 and 'XMPL 3750.HK HK$412' is 412. A code with no suffix looks like
    a price, so it is skipped only when `tickers`, the entry's Ticker(s) line, names it: beside
    '0700.HK, 1024.HK', 'HK closes 2027-01-04 (0700 HK$355.5, 1024 HK$24.50)' is 355.5.
    An explicit ISO code right after (or before) the number wins over symbols; then a symbol
    right before it ('**$18.25**').
    Only when neither touches the number does a code or symbol elsewhere in the text decide, so
    'NAV $18.25 and USD/JPY 149.60' is USD. ¥ reads as JPY: the log writes yuan as CNY.
    Pence figures come back in GBX; only the price reader can tell whether a London line trades in pence."""
    if not s:
        return None, None
    m = _price_number(s, {t.split(".")[0] for t in split_tickers(tickers)[0]})
    if not m:
        return None, None
    val = float(m.group(1).replace(",", ""))
    tail = s[m.end():m.end() + 1]
    head = s[:m.start()]
    code = (re.match(r"\s*(" + _CCY_CODES + r")\b", s[m.end():])
            or re.search(r"\b(" + _CCY_CODES + r")\s*[$£€¥]?\s*$", head))
    sym = re.search(r"(HK\$|A\$|[$£€¥])\s*$", head)
    if code:
        units = code.group(1)
        if units == "GBp":
            units = "GBX"
    elif sym:
        units = {"HK$": "HKD", "A$": "AUD", "$": "USD", "£": "GBP", "€": "EUR", "¥": "JPY"}[sym.group(1)]
    elif "GBX" in s or "GBp" in s or tail.lower() == "p":
        units = "GBX"
    elif "£" in s:
        units = "GBP"
    elif "€" in s and "$" not in s:
        units = "EUR"
    elif "JPY" in s.upper() or "¥" in s:
        units = "JPY"
    elif "A$" in s:
        units = "AUD"
    elif "HK$" in s:
        units = "HKD"
    elif "$" in s:
        units = "USD"
    else:
        units = None
    if tail.lower() == "k" and units == "GBP":  # 'NAV £102.3k' (BOOK entries; not price-scored anyway)
        val *= 1000
    return val, units


_REF_PART = re.compile(r"[;·]|(?<!\d),|,(?!\d{3}(?!\d))|\s+/\s+")
_REF_FX_LEAD = re.compile(rf"^\s*[*`~]*(?P<base>{_CCY_CODES})/(?P<quote>{_CCY_CODES})\b")
_REF_QUOTE = re.compile(
    rf"\s*[:=]?\s*[~*` ]*(?P<quote>(?:(?:{_CCY_CODES})\s*)?"
    rf"(?:HK\$|A\$|US\$|[$£€¥₩])?\s*(?P<number>\d+(?:,\d{{3}})*(?:\.\d+)?)"
    rf"(?:\s*(?:{_CCY_CODES}|p(?:\s*GB[pX])?)\b)?)(?![\w.])"
)
_NOT_PRICE = re.compile(r"[*`\s]*(?:%|[kmb]n?\b|NAV\b|mcap\b)", re.I)


def _leading_ref_quote(text):
    m = _REF_QUOTE.match(text)
    if not m or _DATE.match(text, m.start("number")) or _NOT_PRICE.match(text, m.end()):
        return None
    # Parse only the quote, not the currency of a nearby listing or an alternate price in a note.
    value, units = parse_ref_price(m.group("quote").replace("₩", "KRW "))
    return m.end(), (value, units)


def _name_aliases_for(symbols):
    """{casefolded verified name: set of matching raw entry symbols} for entity names or
    aliases that name at least one of this entry's symbols."""
    import entities
    yahoo_to_raw = {}
    for raw in symbols:
        yahoo_to_raw.setdefault(str(yahoo_symbol(raw)).upper(), set()).add(raw)
    by_name = {}
    for e in entities.registry()["entities"].values():
        listings = {str(x).strip().upper() for x in (e.get("listings") or [])}
        matched = set()
        for y, raws in yahoo_to_raw.items():
            if y in listings:
                matched.update(raws)
        if not matched:
            continue
        names = ([e.get("name")] if e.get("name") else []) + list(e.get("aliases") or [])
        for name in names:
            n = str(name).strip()
            if n:
                by_name.setdefault(n.casefold(), set()).update(matched)
    return by_name


def ref_quote_for_ticker(s, tickers, ticker, *, requested=None):
    """Price, units and quote symbol for a listing from entry_symbols.

    Multi-ticker lines name quotes before the price or in parentheses after it. A verified
    entity name or alias labels a quote only when it identifies one of the entry's listings (or
    its units then pick one); an unlabelled quote can be assigned only when its stated units
    identify one listing. If the line doesn't identify a quote for the listing, the first price
    is not a substitute. A single-ticker line that opens with a different FX pair needs a
    labelled quote or one unambiguous currency-tagged amount, not the first number."""
    if not s or not ticker:
        return None, None, ticker
    symbols = {t for t in _ticker_tokens(tickers) if t == "BOOK" or is_plausible_ticker(t)}
    listing_symbol = ticker
    requested = (requested or ticker).upper()
    if requested in symbols and (requested == ticker or yahoo_symbol(requested) == ticker):
        ticker = requested
    elif ticker not in symbols:
        spellings = {t for t in symbols if yahoo_symbol(t) == ticker}
        if len(spellings) != 1:
            return None, None, listing_symbol
        ticker = spellings.pop()

    def result(quote):
        value, units = quote
        # As in ref_listing, a stated currency can identify the listing as written over the IBKR mapping.
        if (units and quote_units(listing_symbol) is not None
                and not ccy_matches(units, listing_symbol) and ccy_matches(units, ticker)):
            return value, units, ticker
        return value, units, listing_symbol

    single = len(symbols) == 1
    if single:
        fx_lead = _REF_FX_LEAD.match(s)
        if ticker == "BOOK" or not fx_lead or fx_lead.group("base", "quote") == fx_pair(ticker):
            return result(parse_ref_price(s, tickers))
    symbols.discard("BOOK")

    aliases = {}
    for symbol in symbols:
        base = symbol.split(".")[0]
        pair = fx_pair(symbol)
        for alias in {base, base.lstrip("0") if base.isdigit() else base,
                      "/".join(pair) if pair else base}:
            aliases.setdefault(alias, set()).add(symbol)
    labels = sorted(symbols | aliases.keys(), key=lambda t: (-len(t), t))
    label_re = re.compile(r"(?<![\w.^=\-$£€¥₩])(?:" + "|".join(map(re.escape, labels)) + r")(?![\w.^=-])")
    name_map = {n: (next(iter(raws)) if len(raws) == 1 else None)
                for n, raws in _name_aliases_for(symbols).items()}
    name_re = None
    if name_map:
        names = sorted(name_map, key=lambda n: (-len(n), n))
        name_re = re.compile(r"(?<![\w.^=\-$£€¥₩])(?:" + "|".join(map(re.escape, names)) + r")(?![\w.^=-])",
                             re.IGNORECASE)

    def owner(name):
        if name in symbols:
            return name
        candidates = aliases[name]
        return next(iter(candidates)) if len(candidates) == 1 else None

    def label_hits(part):
        found = [(h.start(), h.end(), h.group(), owner(h.group())) for h in label_re.finditer(part)]
        if name_re is not None:
            found += [(h.start(), h.end(), h.group(), name_map.get(h.group().casefold()))
                      for h in name_re.finditer(part)]
        found.sort(key=lambda h: (h[0], -(h[1] - h[0])))
        out, end = [], -1
        for hit in found:
            if hit[0] < end:
                continue
            out.append(hit)
            end = hit[1]
        return out

    def label_at(part, pos):
        hits = []
        m = label_re.match(part, pos)
        if m:
            hits.append((m.end(), m.group(), owner(m.group())))
        if name_re is not None:
            m = name_re.match(part, pos)
            if m:
                hits.append((m.end(), m.group(), name_map.get(m.group().casefold())))
        hits = [h for h in hits if h[2] is not None]
        return max(hits, key=lambda h: h[0]) if hits else None

    named, unlabelled = {}, []
    for part in _REF_PART.split(s):
        labelled = False
        for start, end, text, owner_symbol in label_hits(part):
            if text[0].isdigit() and _CCY_BEFORE.search(part[:start]):
                continue
            price = _leading_ref_quote(part[end:].lstrip("*`"))
            if not price:
                continue
            if owner_symbol is None:
                if price[1]:
                    unlabelled.append(price[1])
                continue
            named.setdefault(owner_symbol, price[1])
            labelled = True
        part = re.sub(r"^\s*ADR(?:-equiv)?\s+", "", part)
        price = _leading_ref_quote(part)
        if not price or labelled:
            continue
        end, quote = price
        suffix = re.match(r"[*`\s]*\(\s*", part[end:])
        hit = label_at(part, end + suffix.end()) if suffix else None
        if hit and part[hit[0]:].lstrip().startswith(")"):
            named.setdefault(hit[2], quote)
        elif quote[1]:
            unlabelled.append(quote)
    if ticker in named:
        return result(named[ticker])
    if single:
        candidates = set(unlabelled)
        return result(next(iter(candidates)) if len(candidates) == 1 else (None, None))
    by_units = {}
    for symbol in symbols:
        _, units = named.get(symbol, (None, None))
        units = units or quote_units(yahoo_symbol(symbol))
        by_units.setdefault("GBX" if units == "GBp" else units, set()).add(symbol)
    inferred = {quote for quote in unlabelled if by_units.get(quote[1]) == {ticker}}
    return result(next(iter(inferred)) if len(inferred) == 1 else (None, None))


def stance_token(s):
    m = _STANCE_TOK.match((s or "").lstrip("*_` "))  # tolerate **bold** stance lines
    return m.group(0) if m else None


def graded_stance(s):
    """The decision token a Stance line stands for, as the scorer and every other reader (fill tags, adherence,
    the review sweep, ...) take it: its first word read through vocab.LEGACY_STANCE_ALIASES
    ('BUY-STAGED' is BUY, 'NEITHER' is PASS), or the word after a vocab.LEGACY_STANCE_PREFIXES word ('STAGED BUY'
    is BUY). Any other word comes back as written, as stance_token gives it."""
    m = _STANCE_TWO.match((s or "").lstrip("*_` "))
    if not m:
        return None
    word = m.group(2) if m.group(1) in LEGACY_STANCE_PREFIXES and m.group(2) else m.group(1)
    return LEGACY_STANCE_ALIASES.get(word, word)


def leg_stance_texts(s, tickers):
    """{ticker: stance clause} for the legacy ticker-led format, one '·' segment per leg.
    The first segment must start with a listed ticker; skip later segments that don't. Match tickers
    through yahoo_symbol, the same way split_tickers reads the Ticker(s) line."""
    out = {}
    for i, seg in enumerate((s or "").split("·")):
        m = _LEG_HEAD.match(seg)
        tk = yahoo_symbol(m.group(1).upper()) if m else None
        if tk == "BOOK" or tk not in tickers:
            if i == 0:
                return {}
            continue
        out.setdefault(tk, m.group(2).strip())
    return out


def leg_stances(s, tickers):
    return {tk: graded_stance(text) for tk, text in leg_stance_texts(s, tickers).items()}


def entry_leg_texts(e):
    tickers, _ = split_tickers(e.get("tickers"))
    return leg_stance_texts(e.get("stance_raw"), tickers)


def entry_leg_stances(e):
    return {tk: graded_stance(text) for tk, text in entry_leg_texts(e).items()}


def directional_call(stance, pct):
    """'right'/'wrong' for a directional stance on a % move; None if not directional."""
    if stance in _LONGISH:
        return "right" if pct > 0 else "wrong"
    if stance in _SHORTISH:
        return "right" if pct < _FLAT_PCT else "wrong"
    return None


def seat_call(stance, pct):
    """Per-seat directional rule: LONG right if up; AVOID/SHORT right if down/flat;
    NEUTRAL/NO_EDGE (anything else) not scored -> None."""
    if stance == "LONG":
        return "right" if pct > 0 else "wrong"
    if stance in ("AVOID", "SHORT"):
        return "right" if pct < _FLAT_PCT else "wrong"
    return None


def _period_for(start, today=None):
    """Smallest yfinance period that reaches back past `start` (datetime.date)."""
    days = ((today or datetime.date.today()) - start).days + 7
    for lim, per in ((31, "1mo"), (93, "3mo"), (186, "6mo"), (366, "1y"), (732, "2y"),
                     (1830, "5y"), (3660, "10y")):
        if days <= lim:
            return per
    return "max"


def _close_on_or_before(hist, day):
    """(date_str, close) of the last finite close on/before `day`, or (None, None)."""
    s = hist["Close"].dropna()
    s = s[s.index <= pd.Timestamp(day)]
    if s.empty:
        return None, None
    return s.index[-1].strftime("%Y-%m-%d"), float(s.iloc[-1])


def _split_factor(splits, day):
    """Product of the recorded split factors after `day` (None when there are none or they are unusable).
    Yahoo restates earlier bars for splits through the end of the fetched series, not just through asof."""
    if splits is None:
        return None
    after = splits[splits.index > pd.Timestamp(day)]
    positive = after[(after > 0) & np.isfinite(after)]
    if positive.empty:
        return None
    factor = positive.prod()
    return float(factor) if 0 < factor < np.inf else None


def ref_price_basis(ref, adjusted, traded, day, splits=None, tol=_REF_DRIFT_PCT):
    """One typed reference price on the return basis of an adjusted close series.

    `adjusted` are dividend- and split-adjusted closes (common.yf_history), `traded` the split-adjusted
    closes that traded (common.traded_history), `splits` the recorded split factors (Stock Splits, may be
    None) and `tol` the drift allowed from the traded close, in percent. Returns (session, start, reason):

      session  the common session the typed price is read on: the last bar both series share on or before
               `day` (the first shared bar when none is that old; None when they share none)
      start    the price `adjusted` closes are divided by for the return since `day`: `ref` first rebased for
               later splits when they explain its distance from the traded close, then lowered as far as
               later dividends lower that close (the session's adjusted/traded ratio); None without a session
      reason   'no-session' (the series share none), 'first-session' (no shared bar on or before `day`, so
               there is no traded close to check drift against), 'split' (`ref` rebased by later splits to
               within `tol`% of the traded close), 'drift' (`ref` more than `tol`% from the traded close and
               no split explains it) or 'matched' (`ref` within `tol`% of the traded close)

    Each dividend lowers every earlier close in `adjusted` but not the typed price, so dividing by `ref`
    itself would leave dividends out of the return while the benchmark, close over close, keeps its own.
    `start` carries that adjustment; the reason is each reader's to act on."""
    if adjusted is None or traded is None:
        return None, None, "no-session"
    both = pd.concat([adjusted, traded], axis=1, keys=["adjusted", "traded"]).dropna()
    if both.empty:
        return None, None, "no-session"
    seen = both[both.index <= pd.Timestamp(day)]
    bar = both.iloc[0] if seen.empty else seen.iloc[-1]
    session = bar.name
    entry_close = None if seen.empty else float(bar["traded"])
    price, reason = float(ref), "first-session" if entry_close is None else "matched"
    if entry_close and abs(ref / entry_close - 1.0) * 100.0 > tol:
        factor = _split_factor(splits, day)
        split_ref = None if factor is None else ref / factor
        if split_ref is not None and abs(split_ref / entry_close - 1.0) * 100.0 <= tol:
            price, reason = split_ref, "split"
        else:
            reason = "drift"
    start = price * float(bar["adjusted"] / bar["traded"])
    return session, start, reason


def score_entry(e, errs, asof=None):
    """Attach price scoring in place. BOOK/multi-ticker/unparseable degrade with a stated gap."""
    tickers, rejected = entry_symbols(e)
    if tickers:
        e["symbols"] = tickers
    if rejected:
        e["non_ticker_tokens"] = rejected
    legs = leg_stances(e.get("stance_raw"), tickers)
    if legs:
        e["stance"] = legs.get(tickers[0]) if len(tickers) == 1 else None
        e["leg_stances"] = legs
    else:
        e["stance"] = graded_stance(e.get("stance_raw"))
    e["outcome"] = ((e.get("outcome_raw") or "").split() or [""])[0].rstrip(",;") or None
    st_out = outcome_state(e.get("outcome_raw"))
    if st_out:
        e["outcome_state"] = st_out
    v2 = e.get("v2") or {}
    if v2.get("run_mode"):
        e["run_mode"] = v2["run_mode"]
    for k in ("model", "prompt_sha", "edge", "source"):
        if v2.get(k):
            e[k] = v2[k]
    if not tickers:
        e["scoring"] = "skipped"
        e["gap"] = (f"no price-scorable symbol in Ticker(s): {e['tickers']!r}" if e.get("tickers")
                    else "no machine-readable Ticker(s) line (process entry)")
        return
    if "BOOK" in tickers:
        e["scoring"] = "book-level; see portfolio run"
        return
    if len(tickers) > 1:
        e["scoring"] = "skipped"
        e["gap"] = f"multi-ticker entry ({len(tickers)} tickers); single-ticker scoring only"
        return
    t = tickers[0]
    ref, units = parse_ref_price(e.get("ref_price_raw"), e.get("tickers"))
    if ref is None:
        e["scoring"] = "skipped"
        e["gap"] = f"no parseable numeric in Ref-price: {e.get('ref_price_raw')!r}"
        return
    e["ref_price"] = rnd(ref, 4)
    e["units"] = units
    try:
        entry_day = datetime.date.fromisoformat(e["date"])
        asof_d = datetime.date.fromisoformat(asof) if asof else datetime.date.today()
    except (KeyError, ValueError):
        e["scoring"] = "skipped"
        e["gap"] = f"unusable entry date / asof for {e.get('id')}"
        return
    hz = v2.get("horizon_days")
    if hz:
        end_day = min(asof_d, entry_day + datetime.timedelta(days=hz))
        e["horizon"] = f"{hz}d"
        e["horizon_days"] = hz
        e["horizon_elapsed"] = asof_d >= entry_day + datetime.timedelta(days=hz)
    else:
        end_day = asof_d
        e["horizon"] = "unspecified"
    period = _period_for(entry_day)
    hist = safe(lambda: yf_history(t, period), f"{e['id']} {t} price fetch", errs)
    if hist is None or hist.empty:
        e["scoring"] = "skipped"
        e["gap"] = f"no price data for {t}"
        return
    end_date, last = _close_on_or_before(hist, end_day)
    if last is None or not np.isfinite(last):
        # A NaN last close would silently grade the call "wrong" (NaN > 0 is False) and then
        # blow up the by-stance average, since rnd(NaN) is None. Degrade with a stated gap.
        e["scoring"] = "skipped"
        e["gap"] = f"no finite close for {t} on/before {end_day.isoformat()} (stale/suspended line)"
        return
    traded = safe(lambda: traded_history(t, period), f"{e['id']} {t} traded price fetch", errs)
    if traded is None or traded.empty:
        e["scoring"] = "skipped"
        e["gap"] = f"no traded closes for {t}: the Ref-price cannot be put on the dividend-adjusted basis of the return"
        return
    q, adjusted_q = quote_units(t, traded), quote_units(t, hist)
    ref, units = in_quote_units(ref, units, t, traded)
    if q is None or adjusted_q is None:
        gap = f"{t}: quote currency missing from price source"
    elif q != adjusted_q:
        gap = f"{t}: traded and adjusted quotes use different units"
    elif not ccy_matches(units, t, traded):
        gap = f"currency mismatch: Ref-price units {units} vs {t} quote currency {q}; not price-scored"
    else:
        gap = None
    if gap:
        e.update(scoring="skipped", gap=gap)
        return
    splits = hist.get("Stock Splits")
    session, start, reason = ref_price_basis(ref, hist["Close"], traded["Close"], entry_day, splits)
    if start is None:
        e["scoring"] = "skipped"
        e["gap"] = f"no traded closes for {t}: the Ref-price cannot be put on the dividend-adjusted basis of the return"
        return
    e["last_close"] = rnd(_close_on_or_before(traded, end_day)[1], 4)
    e["last_close_date"] = end_date
    e["score_date"] = end_date
    fx = fx_side(e, t)
    if fx:
        e["fx_side"] = fx_side_text(t, fx)
    if reason == "split":
        e["split_adjusted_ref_price"] = rnd(ref / _split_factor(splits, entry_day), 4)
    if reason == "first-session":
        entry_close = None
    else:
        _, entry_close = _close_on_or_before(traded, session)
    if entry_close:
        e["entry_close"] = rnd(entry_close, 4)
        if reason == "drift":
            drift = (ref / entry_close - 1.0) * 100.0
            e["ref_price_flag"] = (f"Ref-price {ref:g} is {drift:+.1f}% vs the entry-date close "
                                   f"{entry_close:g} (>{_REF_DRIFT_PCT:g}%); check the typed ref")
    pct = ((start / last if fx and fx["inverted"] else last / start) - 1.0) * 100.0
    e["pct_move_since_ref"] = rnd(pct, 2)
    e["abs_move_pct"] = e["pct_move_since_ref"]
    # --- benchmark excess over the same window --------------------------------
    bench = v2.get("benchmark") or DEFAULT_BENCHMARK
    e["benchmark"] = bench
    if not v2.get("benchmark"):
        e["benchmark_default"] = True
    bh = safe(lambda: yf_history(bench, period), f"{e['id']} benchmark {bench} fetch", errs)
    if bh is not None and not bh.empty:
        _, b0 = _close_on_or_before(bh, entry_day)
        _, b1 = _close_on_or_before(bh, end_day)
        if b0 and b1 and np.isfinite(b0) and np.isfinite(b1):
            bpct = (b1 / b0 - 1.0) * 100.0
            e["benchmark_move_pct"] = rnd(bpct, 2)
            e["excess_move_pct"] = rnd(pct - bpct, 2)
            xc = directional_call(e["stance"], pct - bpct)
            e["right_excess"] = (xc == "right") if xc else None
        else:
            e["benchmark_gap"] = f"benchmark {bench} has no close at entry/score date"
    else:
        e["benchmark_gap"] = f"no price data for benchmark {bench}"
    st = e["stance"]
    c = directional_call(st, pct)
    if c:
        e["call"] = c
    elif st in _INFO:
        e["call"] = "informational"
    else:
        e["call"] = "unclassified"
        e["gap"] = f"unrecognized stance token {st!r}"
    e["scoring"] = "scored"


def _guard(hits, n):
    """Hit-rate triple: (rate or None, raw rate, note). Rate withheld below MIN_N calls."""
    raw = rnd(hits / n, 2) if n else None
    if n < MIN_N:
        return None, raw, f"n<{MIN_N}"
    return raw, raw, None


def _by_seat(entries):
    seats, excluded_sim = {}, 0
    for e in entries:
        v2 = e.get("v2") or {}
        if not v2.get("seats") or e.get("scoring") != "scored" or e.get("outcome_state"):
            continue
        if v2.get("run_mode") != "committee":
            excluded_sim += v2.get("run_mode") == "simulated"
            continue
        pct = e["pct_move_since_ref"]
        for seat, (stance, conv) in v2["seats"].items():
            c = seat_call(stance, pct)
            if c is None:
                continue
            b = seats.setdefault(seat, {"n": 0, "hits": 0, "right": [], "wrong": []})
            b["n"] += 1
            b["hits"] += c == "right"
            b["right" if c == "right" else "wrong"].append(conv)
    out = {}
    for seat, b in sorted(seats.items()):
        rate, raw, note = _guard(b["hits"], b["n"])
        mean = lambda xs: rnd(sum(xs) / len(xs), 2) if xs else None
        row = {"n": b["n"], "hits": b["hits"], "hit_rate": rate, "hit_rate_raw": raw,
               "mean_conviction_when_right": mean(b["right"]),
               "mean_conviction_when_wrong": mean(b["wrong"])}
        if note:
            row["note"] = note
        out[seat] = row
    return out, excluded_sim


def aggregate(entries, asof):
    scored = [e for e in entries if e.get("scoring") == "scored"]
    # entries already killed/triggered/closed/superseded leave the open mark-to-market hit rate
    graded = [e for e in scored if e.get("call") in ("right", "wrong") and not e.get("outcome_state")]
    hits = sum(1 for e in graded if e["call"] == "right")
    by_stance = {}
    for e in graded:
        b = by_stance.setdefault(e["stance"], {"n": 0, "hits": 0, "moves": []})
        b["n"] += 1
        b["hits"] += e["call"] == "right"
        b["moves"].append(e["pct_move_since_ref"])
    for st, b in by_stance.items():
        b["hit_rate"], b["hit_rate_raw"], note = _guard(b["hits"], b["n"])
        if note:
            b["note"] = note
        b["avg_move_pct"] = rnd(sum(b["moves"]) / len(b["moves"]), 2)
        del b["moves"]
    bucket = {}
    for e in entries:
        if e.get("outcome_state"):
            bk = bucket.setdefault(e["outcome_state"], {"n": 0, "ids": []})
            bk["n"] += 1
            bk["ids"].append(e["id"])
    by_seat, sim_excl = _by_seat(entries)
    is_open = lambda e: (e.get("outcome") or "").lower().startswith("open")
    past = [{"id": e["id"], "review_by": e["review_by"], "outcome": e.get("outcome")}
            for e in entries if e.get("review_by") and e["review_by"] < asof and is_open(e)]
    overall, overall_raw, overall_note = _guard(hits, len(graded))
    out = {
        "entries_total": len(entries),
        "listed": sum(1 for e in entries if e.get("tickers")),  # market entries (incl BOOK)
        "book_entries": sum(1 for e in entries if e.get("scoring", "").startswith("book")),
        "scored": len(graded),
        "informational": [e["id"] for e in scored if e["call"] == "informational"],
        "hits": hits,
        "hit_rate_overall": overall,
        "hit_rate_overall_raw": overall_raw,
        "hit_rate_overall_n": len(graded),
        "by_stance": by_stance,
        "by_seat": by_seat,
        "by_seat_simulated_excluded": sim_excl,
        "by_outcome_state": bucket,
        "past_review_by": past,
        "past_review_by_count": len(past),
        "still_open": sum(1 for e in entries if is_open(e)),
    }
    if overall_note:
        out["hit_rate_overall_note"] = overall_note
    return out


def main():
    ap = argparse.ArgumentParser(description="Score decision-log calls (DECISION_LOG.md + decisions/) vs subsequent price action")
    ap.add_argument("cmd", nargs="?", choices=["entry"], help="'entry' for a single decision")
    ap.add_argument("dec_id", nargs="?", help="e.g. DEC-714 or DEC-20261007-143205 (with 'entry')")
    ap.add_argument("--log", default=_default_log(),
                    help="legacy DECISION_LOG.md; a decisions/ dir beside it is read too")
    ap.add_argument("--asof", default=None, help="YYYY-MM-DD; default today")
    a = ap.parse_args()
    asof = a.asof or datetime.date.today().isoformat()
    try:
        asof = datetime.date.fromisoformat(asof).isoformat()
    except ValueError:
        raise ValueError(f"--asof must be a valid YYYY-MM-DD date, got {asof!r}")
    if not os.path.exists(a.log):
        raise FileNotFoundError(f"decision log not found: {a.log}")
    entries = parse_log(a.log)
    errs = []
    caveats = ["directional price move is a weak proxy for decision quality; scored at min(asof, entry+Horizon-days) "
               "when Horizon-days is set, else at asof (horizon 'unspecified')",
               "flat threshold +2% favors PASS/TRIM stances; ref prices kept in quote units (GBX for .L)",
               "later splits rebase the logged Ref-price when they explain drift from the entry-date close; "
               "split_adjusted_ref_price then replaces it in the return",
               "moves include dividends, the entry's and the benchmark's alike; entry_close and last_close are the "
               "closes that traded, so last_close / ref_price - 1 leaves the dividends out",
               "excess move = abs move vs Ref-price minus benchmark move over the same window, local-currency "
               "asset vs the benchmark's own currency (no FX adjustment); hit rates withheld below n=10"]

    if a.cmd == "entry":
        if not a.dec_id:
            raise ValueError("usage: decision_scoring.py entry DEC-nnn")
        e = next((x for x in entries if x["id"].upper() == a.dec_id.upper()), None)
        if e is None:
            raise ValueError(f"{a.dec_id} not found in {a.log}")
        score_entry(e, errs, asof)
        e["past_review_by"] = bool(e.get("review_by") and e["review_by"] < asof)
        jprint({"asof": asof, "log": a.log, "entry": e,
                "caveats": caveats, "errors": errs or None})
        return

    market = [e for e in entries if e.get("tickers")]
    for e in market:
        score_entry(e, errs, asof)
    non_market = [{"id": e["id"], "date": e["date"], "type": e.get("type"), "title": e["title"]}
                  for e in entries if not e.get("tickers")]
    jprint({"asof": asof, "log": a.log,
            "entries": market,
            "non_market_entries": non_market,
            "aggregate": aggregate(entries, asof),
            "caveats": caveats,
            "errors": errs or None})


if __name__ == "__main__":
    main_guard(main)
