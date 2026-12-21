"""Score the committee's own DECISION_LOG calls against subsequent price action.

Parses decision entries ('### DEC-nnn' / '### DEC-YYYYMMDD-HHMMSS' headers + the
machine-readable '- Ticker(s): / - Ref-price: / - Stance: / - Review-by: / - Outcome:
/ - Link:' block, plus the optional v2 lines Horizon-days / Benchmark / Trigger / Kill /
Run-mode / Seats) from the frozen legacy DECISION_LOG.md plus one-file-per-entry
decisions/*.md beside it (see tools/decision_log.py),
fetches price history from the entry date per single-ticker entry, and classifies each
call directionally at min(asof, entry date + Horizon-days), with excess return vs a
benchmark (default SPY). Consumers: CIO review-sweep, trade-historian. Directional price
move is a WEAK proxy for decision quality -- a review prompt, not a verdict
(cf. Brier-style calibration lit: grade the process, not one price path).

This module also owns the shared v2 parser (`parse_machine_v2`) and the Outcome
vocabulary used by decision_log.py (check) and decision_review.py (sweep / close).

CLI:
  python decision_scoring.py [--log ../DECISION_LOG.md] [--asof YYYY-MM-DD]
  python decision_scoring.py entry DEC-014 [--log ../DECISION_LOG.md]
  python decision_scoring.py entry DEC-20261007-143205   # entry from decisions/
"""
import argparse
import datetime
import os
import re
import numpy as np
import pandas as pd
from common import jprint, rnd, parse_list, safe, yf_history, quote_currency, main_guard
from vocab import DECISION_TOKENS, INFO, LONGISH, SEAT_STANCES, SHORTISH

# Decision id: new UTC-timestamp form is tried FIRST so DEC-20261007-143205 is never
# truncated to the legacy-looking DEC-20261007; legacy is DEC-001..DEC-138 (3+ digits).
DEC_ID_RE = r"DEC-\d{8}-\d{6}|DEC-\d{3,}"
_HEADER = re.compile(r"^###\s+(" + DEC_ID_RE + r")\s+[—–-]+\s+(\d{4}-\d{2}-\d{2})\s+[—–-]+\s+(.*)$")
_FIELD = re.compile(r"^-\s+(Ticker\(s\)|Ref-price|Stance|Review-by|Outcome|Link):\s*(.*)$")
_V2_FIELD = re.compile(r"^-\s+(Horizon-days|Benchmark|Trigger|Kill|Run-mode|Seats"
                       r"|P-thesis|P-fill|P-baseline|Scenarios|Fair-value|User-prior|Model|Prompt-SHA|Edge|Source|Forecast):\s*(.*)$")
_FORECAST_RESULT = re.compile(r"^-\s+Forecast-result:\s*(.*)$")
_NUM = re.compile(r"([0-9][\d,]*(?:\.\d+)?)")
_STANCE_TOK = re.compile(r"[A-Z][A-Z\-]*")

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
# G-10: faster calibration evidence. `- Forecast: F1 | P 0.65 | by 2027-02-20 | <observable>`, one to three per entry.
# An observable `excess > 0` / `excess < 0` is machine-resolved (GBP excess of the entry's single ticker over its
# Benchmark from the entry date to `by`); anything else is an `event`, resolved by hand with a
# `- Forecast-result: F1 | yes | 2027-02-21 | <note>` line.
MAX_FORECASTS = 3
FORECAST_MAX_DAYS = 365
_FORECAST_ID = re.compile(r"F\d+")
_FORECAST_P = re.compile(r"P\s*[ =]\s*([0-9]*\.?[0-9]+)")
_FORECAST_EXCESS = re.compile(r"excess\s*([<>])\s*0")


def parse_forecast(val):
    """'F1 | P 0.65 | by 2027-02-20 | <observable>' -> ({id, p, by, observable, kind, op}, None) or (None, error)."""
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
#   - P-thesis: 0.62
#   - Scenarios: bull 175 (0.25) | base 100 (0.45) | bear 50 (0.30) USD
#   - Fair-value: 90 / 105 / 125 USD          (p25 / p50 / p75)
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
    """'bull 175 (0.25) | base 100 (0.45) | bear 50 (0.30) USD' -> ([{name,target,p}], ccy, errors)."""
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
    text ('event: Q1 FY27 print 2027-02-11, SRA orders >= 5 GW') is the check-by date the
    digest uses to raise a "gate check due" item once the event has passed."""
    raw = raw.strip()
    if raw.lower().startswith("event:"):
        txt = raw[6:].strip()
        if not txt:
            return None, f"empty event line: {raw!r}"
        dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", txt)   # optional check-by date: 'event: Q1 print 2027-02-11 ...'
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
    return {"kind": "price", "raw": raw, "ticker": m.group("ticker"), "series": m.group("series"),
            "op": m.group("op"), "level": float(m.group("level").replace(",", "")),
            "ccy": m.group("ccy"), "token": tok, "after": after, "requires": requires}, None


def parse_machine_v2(entry_text):
    """Parse the optional v2 machine lines of ONE entry (text or list of lines).

    Returns {horizon_days, benchmark, triggers, kills, run_mode, seats, p_thesis, p_fill, p_baseline,
    scenarios, scenario_ccy, fair_value, user_prior, model, prompt_sha, edge, source, forecasts,
    forecast_results, errors, present}.
    forecasts: [{id, p, by, observable, kind: excess|event, op}] (G-10; `- Forecast:` lines, repeatable);
    forecast_results: {id: {hit, date, note}} from `- Forecast-result:` lines (not a v2 line: `present` ignores it).
    edge / source: the lower-cased token (EDGE_TYPES / SOURCES) when the line is present and valid, else None.
    model / prompt_sha: the token or "none" when the line is present and valid, else None.
    p_fill / p_baseline are None when the line is absent (grammar '- P-fill: 0.40', '- P-baseline: 0.55').
    seats = {seat: (stance, conviction)}; triggers/kills = lists of dicts
    ({kind:'price', ticker, series, op, level, ccy, token, after, requires} | {kind:'event', text}).
    A price line may end '| after: YYYY-MM-DD' (evaluation window starts then) and/or
    '| requires: tok1, tok2' (free confirmation tokens, echoed by the watcher, never evaluated).
    `present` is True when at least one v2 line was seen; `errors` lists every malformed line."""
    lines = entry_text.splitlines() if isinstance(entry_text, str) else list(entry_text)
    out = {"horizon_days": None, "benchmark": None, "triggers": [], "kills": [],
           "run_mode": None, "seats": {}, "p_thesis": None, "p_fill": None, "p_baseline": None,
           "scenarios": [], "scenario_ccy": None,
           "fair_value": None, "user_prior": None, "model": None, "prompt_sha": None,
           "edge": None, "source": None, "forecasts": [], "forecast_results": {},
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
                   "Fair-value", "User-prior", "P-fill", "P-baseline", "Model", "Prompt-SHA", "Edge", "Source"):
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
                out["scenarios"], out["scenario_ccy"] = rows, ccy
        elif key == "Fair-value":
            fm = _FV_LINE.match(val)
            if not fm:
                out["errors"].append(f"Fair-value must be '<p25> / <p50> / <p75> <CCY>'; got {val!r}")
            else:
                a, b, c = _f(fm.group("a")), _f(fm.group("b")), _f(fm.group("c"))
                if not a <= b <= c:
                    out["errors"].append(f"Fair-value must be ascending p25 <= p50 <= p75; got {val!r}")
                else:
                    out["fair_value"] = {"p25": a, "p50": b, "p75": c, "ccy": fm.group("ccy")}
        elif key == "User-prior":
            if val:
                out["user_prior"] = val
            else:
                out["errors"].append("User-prior is empty; omit the line or say 'none stated'")
        elif key in ("Trigger", "Kill"):
            d, err = _parse_price_line(val, key == "Trigger")
            if err:
                out["errors"].append(f"{key}: {err}")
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


def ccy_matches(ccy, ticker):
    """Does a stated currency code match what yfinance quotes `ticker` in?

    common.quote_currency says GBP for .L lines but yfinance quotes them in PENCE, so for
    those the matching code is GBp/GBX and a pound figure ('GBP') is a 100x mismatch.
    Never auto-converts; callers flag a gap instead."""
    if not ccy:
        return True
    q = quote_currency(ticker)
    if q == "GBP":
        return ccy in ("GBp", "GBX")
    return ccy.upper() == q and ccy not in ("GBp", "GBX")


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
        f_ = _FIELD.match(ln)  # exact 'Review-by' (hyphen); prose 'Review by' won't match
        if f_:
            key = {"Ticker(s)": "tickers", "Ref-price": "ref_price_raw", "Stance": "stance_raw",
                   "Review-by": "review_by", "Outcome": "outcome_raw",
                   "Link": "link_raw"}[f_.group(1)]
            val = f_.group(2).strip()
            if key == "link_raw":
                val = val.strip("` ")
            cur.setdefault(key, val)
    for e in entries:
        raw = e.pop("_v2_lines", None)
        if raw:
            e["v2"] = parse_machine_v2(raw)
    return entries


def parse_log(path):
    """Decision entries -> list of entry dicts (raw machine-readable fields).

    Order: entries from decisions/*.md beside the log (new timestamp ids), sorted
    newest-first by id, THEN the legacy DECISION_LOG.md entries in file order.
    So entries[0] is always the newest decision, and legacy duplicate-id /
    position semantics are unchanged."""
    with open(path, encoding="utf-8") as f:
        legacy = _parse_lines(f.read().splitlines())
    new = []
    ddir = os.path.join(os.path.dirname(os.path.abspath(path)), "decisions")
    if os.path.isdir(ddir):
        for fn in sorted(os.listdir(ddir)):
            if not fn.endswith(".md"):
                continue
            with open(os.path.join(ddir, fn), encoding="utf-8") as f:
                new.extend(_parse_lines(f.read().splitlines()))
    new.sort(key=lambda e: e["id"], reverse=True)
    return new + legacy


def parse_ref_price(s):
    """First parseable numeric in a Ref-price string, kept in quote units.
    Handles '$215.62 USD (~$216)', '1399p GBX', '197.6 GBp', '$1,769 USD / €1,548',
    '161.28 JPY per USD', 'KRW 1,443,000'. An explicit ISO code right after (or before)
    the number wins over symbols. RR.L-style pence quotes stay in GBX -- yfinance quotes
    .L tickers in pence, so they compare directly."""
    if not s:
        return None, None
    m = _NUM.search(s)
    if not m:
        return None, None
    val = float(m.group(1).replace(",", ""))
    tail = s[m.end():m.end() + 1]
    code = (re.match(r"\s*(" + _CCY_CODES + r")\b", s[m.end():])
            or re.search(r"\b(" + _CCY_CODES + r")\s*[$£€]?\s*$", s[:m.start()]))
    if code:
        units = code.group(1)
        if units == "GBp":
            units = "GBX"
    elif "GBX" in s or "GBp" in s or tail.lower() == "p":
        units = "GBX"
    elif "£" in s:
        units = "GBP"
    elif "€" in s and "$" not in s:
        units = "EUR"
    elif "JPY" in s.upper():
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


def stance_token(s):
    m = _STANCE_TOK.match((s or "").lstrip("*_` "))  # tolerate **bold** stance lines
    return m.group(0) if m else None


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


def score_entry(e, errs, asof=None):
    """Attach price scoring in place. BOOK/multi-ticker/unparseable degrade with a stated gap."""
    tickers = parse_list(e.get("tickers"))
    e["stance"] = stance_token(e.get("stance_raw"))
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
        e["gap"] = "no machine-readable Ticker(s) line (process entry)"
        return
    if tickers == ["BOOK"]:
        e["scoring"] = "book-level; see portfolio run"
        return
    if len(tickers) > 1:
        e["scoring"] = "skipped"
        e["gap"] = f"multi-ticker entry ({len(tickers)} tickers); single-ticker scoring only"
        return
    t = tickers[0]
    ref, units = parse_ref_price(e.get("ref_price_raw"))
    if ref is None:
        e["scoring"] = "skipped"
        e["gap"] = f"no parseable numeric in Ref-price: {e.get('ref_price_raw')!r}"
        return
    e["ref_price"] = rnd(ref, 4)
    e["units"] = units
    if units and not ccy_matches(units, t):
        e["scoring"] = "skipped"
        e["gap"] = (f"currency mismatch: Ref-price units {units} vs {t} quote currency "
                    f"{quote_currency(t)}{' (pence)' if quote_currency(t) == 'GBP' else ''}; not price-scored")
        return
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
    e["last_close"] = rnd(last, 4)
    e["last_close_date"] = end_date
    e["score_date"] = end_date
    pct = (last / ref - 1.0) * 100.0
    e["pct_move_since_ref"] = rnd(pct, 2)
    e["abs_move_pct"] = e["pct_move_since_ref"]
    _, entry_close = _close_on_or_before(hist, entry_day)
    if entry_close and np.isfinite(entry_close):
        e["entry_close"] = rnd(entry_close, 4)
        drift = (ref / entry_close - 1.0) * 100.0
        if abs(drift) > _REF_DRIFT_PCT:
            e["ref_price_flag"] = (f"Ref-price {ref:g} is {drift:+.1f}% vs the entry-date close "
                                   f"{entry_close:g} (>{_REF_DRIFT_PCT:g}%); check the typed ref")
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
    ap.add_argument("dec_id", nargs="?", help="e.g. DEC-014 or DEC-20261007-143205 (with 'entry')")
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
