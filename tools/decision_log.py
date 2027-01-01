"""Allocate, scaffold, validate and list decision-log entries (one file per entry).

New decisions live in decisions/DEC-YYYYMMDD-HHMMSS.md (UTC timestamp id), NOT in
the frozen legacy DECISION_LOG.md (legacy DEC-NNN entries). One file per entry means
parallel sessions/worktrees never touch the same lines: no numbering race, no
ordering rule, no shared insertion anchor. Never hand-pick an id -- use `new`.

Each file holds ONE entry block: a '### <ID> — <YYYY-MM-DD> — <title> (<type>)'
header, then the machine-readable lines decision_scoring.py keys on
(Ticker(s) / Ref-price / Stance / Review-by), then Decision / Rationale / Context /
Agents/Tools / Kill / invalidation / Outcome / Link.

CLI:
  python decision_log.py next-id
  python decision_log.py new --type thesis|trade|theme|process|risk --title "..."
         [--ticker X] [--ref-price "$1.00 USD"] [--stance "PASS ..."]
         [--review-by YYYY-MM-DD] [--link theses/<run>/THESIS.md]
         [--horizon-days N] [--benchmark SPY] [--trigger "XMPL.DE close <= 124 EUR -> BUY"]...
         [--kill "XMPL.DE weekly-close < 92 EUR"]... [--run-mode committee|simulated|none]
         [--model claude-opus-5-5] [--prompt-sha <12 hex>]
         [--edge informational|analytical|behavioural|structural|none]
         [--source user-prompt|screen|watch-trigger|holding-review]
         [--forecast "F1 | P 0.55 | by 2027-12-15 | excess > 0"]...   # 1-3, repeatable (G-10)
         [--from-run theses/<run>]   # prefills Seats + Run-mode + Model + Prompt-SHA + Source from verdicts.json / run_manifest.json
  python decision_log.py check          # exits non-zero on any violation
  python decision_log.py list [--json]  # newest first

         [--p-thesis 0.6] [--p-fill 0.4] [--p-baseline 0.55] [--scenarios "bull 171 (0.25) | base 128 (0.45) | bear 87 (0.30) EUR"]
         [--fair-value "108 / 126 / 147 EUR"] [--user-prior "asked: should I buy now?"]

Optional v2 machine lines (after Review-by, before Decision; grammar in decision_scoring.py):
  Horizon-days / Benchmark / Trigger (repeatable) / Kill (repeatable) / Run-mode / Model / Prompt-SHA / Edge / Source /
  Forecast (repeatable) / Seats / P-thesis / P-fill / P-baseline / Scenarios / Fair-value / User-prior /
  Hold-size ('<n>% NAV', the size you would buy today) / Re-underwrite (YYYY-MM-DD, 1-180 days out): both required
  on a thesis/trade HOLD from HOLD_HURDLE_FROM.
From MACHINE_V4_FROM on, thesis/trade entries must state
  '- Model: <id>'       the model that ran the committee (e.g. claude-opus-5-5); the seats have no
                       `model:` frontmatter, so they inherit the orchestrating model.
  '- Prompt-SHA: <hex>'  tools/prompt_version.prompt_sha(): content hash of ORCHESTRATOR.md + agents/**.
`none` is allowed for either only when Run-mode is none. `new` resolves Model as --model > the run's
run_manifest.json `model` (--from-run) > env COMMITTEE_MODEL > placeholder, and Prompt-SHA as --prompt-sha >
the manifest `prompt_sha` (--from-run; an older run without it keeps the placeholder and is reported under
"gaps", never back-filled) > the CURRENT prompt hash when there is no --from-run. Earlier entries: optional,
but must parse if present. tools/scorecard.py breaks results down by_run_mode and by_model.
From the same id (MACHINE_V4_FROM) thesis/trade entries also need (G-14a)
  '- Edge: informational | analytical | behavioural | structural | none'   the kind of edge the call claims
                       (`behavioral` is accepted and written as `behavioural`; exactly one value)
  '- Source: user-prompt | screen | watch-trigger | holding-review'   where the idea came from
`new` takes --edge / --source (checked before an id is claimed); --from-run reads Source from the run's
run_manifest.json `source` (set by run_scaffold.py --source), and an explicit --source wins. Edge has no
default: the CIO states it. Earlier entries: optional, but must parse if present. tools/scorecard.py
also breaks results down by_edge and by_source.
From MACHINE_V4_FROM on, thesis/trade entries whose stance needs P-thesis also carry 1 to 3 (G-10)
  '- Forecast: F1 | P 0.55 | by 2027-12-15 | <observable>'   short-dated calibration evidence
`F<digits>` ids are unique within the entry; `by` is after the entry date and at most 365 days after it. The
observable `excess > 0` (or `< 0`) is machine-resolved by tools/scorecard.py: the GBP total-return excess of the
entry's single ticker over its Benchmark line, from the entry date to `by` (`check` requires exactly one non-BOOK
ticker and a Benchmark line). Any other text is an event forecast (a KPI at the next print), resolved by hand:
  python tools/decision_review.py resolve <DEC-ID> F1 yes|no [--date YYYY-MM-DD] [--note "..."]
which writes '- Forecast-result: F1 | yes | 2027-02-21 | <note>' after the Outcome line (event forecasts only;
at most one per id). The scorecard Brier-scores resolved forecasts and the digest lists the due ones.
Earlier entries: optional, but must parse if present.
A price Trigger/Kill line takes two optional pipe-separated suffixes, in any order:
  '| after: YYYY-MM-DD' (the watcher evaluates the level only from that date) and
  '| requires: tok1, tok2' (conditions the watcher cannot check; it echoes them as "confirm before acting").
  e.g. --trigger "XMPL.DE close <= 124 EUR -> BUY | after: 2027-01-04 | requires: print-gate, halt-adds-lift"
From SEMANTIC_FROM on, `check` also verifies each price line's currency against its ticker's quote
currency, that its ticker is listed in Ticker(s), and that `after:` is not before the entry date.
From MACHINE_V3_FROM on, thesis/trade entries with a directional or WAIT-FOR stance need P-thesis.
From that same id (decision_scoring.P12M_FROM) P-thesis is ONE uniform event: the probability that the
name's GBP total return beats the entry's Benchmark over the 365 days from the entry date (AVOID / SELL /
EXIT / TRIM / PASS: that it UNDERPERFORMS), i.e. "the call's direction is right over 12 months", resolved at
day 365 whatever Horizon-days says. Entries before that id keep the older horizon-resolved meaning.
  '- P-fill: 0.40'     probability that at least one price Trigger fires within 90 days of the entry
                       date (an `after:` suffix is respected); `check` requires it for WAIT-FOR entries
                       from that id on that carry at least one price Trigger.
  '- P-baseline: 0.55' optional: ONE model call's forecast of the same 12-month event as P-thesis, made
                       from the digest before the committee ran (--from-run prefills it from
                       <run>/baseline.json key p_thesis when that file exists). tools/scorecard.py
                       compares the committee's Brier with it. Must be in [0,1].
tools/scorecard.py scores P-thesis with the Brier rule.
`check` requires them for thesis/trade entries from MACHINE_V2_FROM on (earlier entries: optional,
but must parse if present), and validates the Outcome token from that point too.

`check` waives the errors of merged entries listed in config/decision_check_exempt.json (they cannot be
repaired: scripts/contract_check.py freezes all but their Outcome line) and reports them under "waived";
an exemption whose entry has no errors fails the check. Fix new entries before merge; never list them.
The last key, "summary", is the verdict in one line: "ok: 0 errors, 4 waived, 12 checked", or "FAILED: ...".

Env: DEC_NOW=<ISO UTC timestamp> overrides the clock (tests / reproducible ids).
Options --dir / --log redirect decisions/ and the legacy DECISION_LOG.md.
"""
import argparse
import datetime
import json
import os
import re
import sys

from common import jprint, main_guard, quote_units
from decision_scoring import (DEC_ID_RE, EDGE_TYPES, FILL_WINDOW_DAYS, FORECAST_MAX_DAYS, MAX_FORECASTS,
                              OUTCOME_TOKENS, P12M_FROM, RUN_MODES, SOURCES, ccy_matches, norm_edge, norm_source, outcome_valid, parse_machine_v2)
from vocab import DECISION_TOKENS, LONGISH, SHORTISH

_P_REQUIRED = frozenset(LONGISH) | frozenset(SHORTISH) | {"WAIT-FOR"}

# Ids compare lexicographically (DEC-YYYYMMDD-HHMMSS); legacy DEC-NNN ids are always "before".
MACHINE_V2_FROM = "DEC-20261112-000000"
# From this id on, thesis/trade entries with a directional or WAIT-FOR stance must state a
# probability (P-thesis) so tools/scorecard.py can score them with a proper scoring rule.
MACHINE_V3_FROM = "DEC-20261116-000000"
# From this id on `check` also validates what the price Trigger/Kill lines SAY: currency vs the
# ticker's quote currency, ticker listed in Ticker(s), `after:` date not before the entry date.
SEMANTIC_FROM = "DEC-20261116-000000"
# From this id on thesis/trade entries must record the Model and the Prompt-SHA that produced them
# (`none` only when Run-mode is none), so a calibration record spanning model changes can be read.
# G-14a: the same cut-off requires the Edge and Source lines (Edge: none is a valid claim).
MACHINE_V4_FROM = "DEC-20261118-000000"
# From this id on a thesis/trade HOLD must name the size it would buy today (Hold-size) and the date it is
# re-underwritten (Re-underwrite), so a HOLD clears the same bar as a new buy and cannot run on unreviewed.
HOLD_HURDLE_FROM = "DEC-20261226-000000"
HOLD_REUNDERWRITE_MAX_DAYS = 180

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TYPES = ("thesis", "trade", "theme", "process", "risk")
# Stance vocabulary from ORCHESTRATOR.md step 7; the line must START with one bare token.
# POLICY (added by DEC-20991020-083200) is for standing-limit / rule entries; pair it with
# Ticker(s): BOOK so decision_scoring treats it as book-level and never price-scores it.
STANCE_TOKENS = DECISION_TOKENS  # vocabulary lives in vocab.py (back-compat name)

_NEW_ID = re.compile(r"^DEC-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})$")
_HDR = re.compile(r"^###\s+(\S+)\s+[—–-]+\s+(\d{4}-\d{2}-\d{2})\s+[—–-]+\s+(.+?)\s*$")
_STANCE = re.compile(r"(?:" + "|".join(re.escape(t) for t in STANCE_TOKENS) + r")(?![A-Za-z\-])")
_MACHINE = ("Ticker(s)", "Ref-price", "Stance", "Review-by")
_V2 = ("Horizon-days", "Benchmark", "Trigger", "Kill", "Run-mode", "Model", "Prompt-SHA", "Edge", "Source", "Forecast", "Seats",
       "P-thesis", "P-fill", "P-baseline", "Scenarios", "Fair-value", "User-prior", "Hold-size", "Re-underwrite")
_REQUIRED = _MACHINE + ("Outcome", "Link")


def default_dir():
    return os.path.join(ROOT, "decisions")


def default_log():
    return os.path.join(ROOT, "DECISION_LOG.md")


def now_utc():
    """Current UTC time, truncated to the second; DEC_NOW (ISO) overrides it."""
    raw = os.environ.get("DEC_NOW")
    if raw:
        dt = datetime.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        return dt.replace(microsecond=0)
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, microsecond=0)


def make_id(dt):
    return dt.strftime("DEC-%Y%m%d-%H%M%S")


def next_id(ddir, taken=()):
    """First free id at or after 'now' (bumps +1s while decisions/<id>.md exists or the id is in `taken`)."""
    dt = now_utc()
    while make_id(dt) in taken or os.path.exists(os.path.join(ddir, make_id(dt) + ".md")):
        dt += datetime.timedelta(seconds=1)
    return make_id(dt)


def _fmt_conv(c):
    c = float(c)
    return str(int(c)) if c == int(c) else f"{c:g}"


def seats_line(seats):
    """{seat: (stance, conviction)} -> 'a=LONG:6, b=AVOID:6' (insertion order)."""
    return ", ".join(f"{s}={st}:{_fmt_conv(c)}" for s, (st, c) in seats.items())


def render(dec_id, date, title, typ, ticker=None, ref_price=None, stance=None,
           review_by=None, link=None, horizon_days=None, benchmark=None, triggers=(),
           kills=(), run_mode=None, seats=None, p_thesis=None, scenarios=None, fair_value=None,
           user_prior=None, p_fill=None, p_baseline=None, model=None, prompt_sha=None,
           edge=None, source=None, forecasts=(), prose=None,
           hold_size_pct=None, re_underwrite=None):
    """Entry skeleton. Market types get <placeholders> that `check` refuses to pass;
    'process' entries leave the machine lines blank (they are not price-scored). `prose` (call,
    rationale list, context, agents_tools, invalidation) fills the free-text lines too: tools/decision_entry.py."""
    market = typ != "process"
    ph = {"t": "<yfinance tickers, or BOOK>", "r": "<spot at decision time, with currency; BOOK: NAV>",
          "s": "<" + " | ".join(STANCE_TOKENS) + "> <free-text detail after the token>",
          "b": "<YYYY-MM-DD>"}
    pick = lambda val, key: val if val else (ph[key] if market else "")
    pr = prose or {"call": "<hard call + conviction>", "rationale": ["<one-line rationale per driver>"],
                   "context": "<what triggered this; related DEC ids / themes>",
                   "agents_tools": "<agent count + roster, data-pack tools / sources used; n/a if no committee run>",
                   "invalidation": "<what would make this call wrong>"}
    v2 = []
    if horizon_days is not None or market:
        v2.append(f"- Horizon-days: {horizon_days if horizon_days is not None else '<days 1-3650>'}")
    if benchmark:
        v2.append(f"- Benchmark: {benchmark}")
    if p_thesis is not None or (market and typ in ("thesis", "trade")):
        v2.append(f"- P-thesis: {p_thesis if p_thesis is not None else '<0-1: P(12m GBP return beats Benchmark; AVOID/SELL/EXIT/TRIM/PASS: underperforms)>'}")
    if p_fill is not None:
        v2.append(f"- P-fill: {p_fill}")
    elif market and typ in ("thesis", "trade") and triggers and (stance or "").lstrip("*_` ").startswith("WAIT-FOR"):
        v2.append(f"- P-fill: <0-1: P(a price Trigger fires within {FILL_WINDOW_DAYS}d of the entry date)>")
    if p_baseline is not None:
        v2.append(f"- P-baseline: {p_baseline}")
    if scenarios:
        v2.append(f"- Scenarios: {scenarios}")
    if fair_value:
        v2.append(f"- Fair-value: {fair_value}")
    if user_prior:
        v2.append(f"- User-prior: {user_prior}")
    v2 += [f"- Trigger: {t}" for t in triggers]
    v2 += [f"- Kill: {k}" for k in kills]
    if run_mode or market:
        v2.append(f"- Run-mode: {run_mode or '<' + ' | '.join(RUN_MODES) + '>'}")
    if market:
        v2.append(f"- Model: {model or '<model id, e.g. claude-opus-5-5; none if Run-mode none>'}")
        v2.append(f"- Prompt-SHA: {prompt_sha or '<12-hex prompt hash from run_manifest.json; none if Run-mode none>'}")
        v2.append(f"- Edge: {edge or '<' + ' | '.join(EDGE_TYPES) + '>'}")
        v2.append(f"- Source: {source or '<' + ' | '.join(SOURCES) + '>'}")
        if forecasts:
            v2 += [f"- Forecast: {f}" for f in forecasts]
        elif typ in ("thesis", "trade"):
            v2.append(f"- Forecast: F1 | P <0-1> | by <YYYY-MM-DD, within {FORECAST_MAX_DAYS}d> | "
                      "<excess > 0 | KPI at the next print>")
    if hold_size_pct is not None:
        v2.append(f"- Hold-size: {_fmt_conv(hold_size_pct)}% NAV")
    if re_underwrite:
        v2.append(f"- Re-underwrite: {re_underwrite}")
    if seats:
        v2.append(f"- Seats: {seats_line(seats)}")
    lines = [
        f"### {dec_id} — {date} — {title} ({typ})",
        f"- Ticker(s): {pick(ticker, 't')}".rstrip(),
        f"- Ref-price: {pick(ref_price, 'r')}".rstrip(),
        f"- Stance: {pick(stance, 's')}".rstrip(),
        f"- Review-by: {pick(review_by, 'b')}".rstrip(),
        *v2,
        "- Decision:",
        f"  - **Call:** {pr['call']}",
        "- Rationale:",
        *(f"  - {x}" for x in pr["rationale"]),
        f"- Context: {pr['context']}",
        f"- Agents/Tools: {pr['agents_tools']}",
        f"- Kill / invalidation: {pr['invalidation']}",
        "- Outcome: open",
        f"- Link: {link or '<theses/YYYY-MM-DD-TICKER/THESIS.md>'}",
        "",
    ]
    return "\n".join(lines)


def seats_from_run(run_dir):
    """-> (seats {seat: (stance, conviction)}, run_mode) from <run_dir>/verdicts.json, or from
    verdicts.tally_run when the file is absent but a manifest exists. Round-1 rows only (voting
    and non-voting seats), red-team seats excluded."""
    import verdicts
    vp = os.path.join(run_dir, "verdicts.json")
    if os.path.isfile(vp):
        with open(vp, encoding="utf-8") as fh:
            tally = json.load(fh)
    else:
        tally = verdicts.tally_run(run_dir)
    if not isinstance(tally, dict) or tally.get("status") == "legacy-skipped":
        raise ValueError(f"--from-run {run_dir}: no verdicts.json and no schema'd run_manifest.json (legacy run)")
    seats = {}
    for r in tally.get("rows") or []:
        if r.get("round") == 1 and not str(r.get("seat", "")).startswith("redteam-")                 and r.get("stance") and r.get("conviction") is not None:
            seats[r["seat"]] = (r["stance"], r["conviction"])
    mode = tally.get("mode")
    if mode is None:
        man = verdicts._load_manifest(run_dir) or {}
        mode = man.get("mode")
    return seats, mode


def manifest_from_run(run_dir):
    """(model, prompt_sha, source) recorded in <run_dir>/run_manifest.json; a missing/blank value is None."""
    import verdicts
    man = verdicts._load_manifest(run_dir) or {}
    out = []
    for k in ("model", "prompt_sha", "source"):
        v = man.get(k)
        out.append(v.strip() if isinstance(v, str) and v.strip() else None)
    return tuple(out)


def baseline_from_run(run_dir):
    """<run_dir>/baseline.json key `p_thesis` as a probability, or None (missing file, unreadable JSON,
    missing / non-numeric / out-of-range value: never an error)."""
    try:
        with open(os.path.join(run_dir, "baseline.json"), encoding="utf-8") as fh:
            v = json.load(fh).get("p_thesis")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return float(v) if 0.0 <= float(v) <= 1.0 else None
    except (OSError, ValueError, AttributeError):
        return None


def cmd_new(a):
    ddir = a.dir
    # Callers that build the namespace by hand (pre-v2 scripts/tests) may omit the v2 fields.
    for opt in ("run_mode", "from_run", "horizon_days", "benchmark", "trigger", "kill",
                "p_thesis", "p_fill", "p_baseline", "scenarios", "fair_value", "user_prior",
                "model", "prompt_sha", "edge", "source", "forecast"):
        if not hasattr(a, opt):
            setattr(a, opt, None)
    if a.from_run:
        import decision_entry
        if a.type in ("thesis", "trade") and decision_entry.needs_data(a.from_run):
            raise ValueError("this run states its decision in decision.json (config/decision.example.json); then run "
                             f"tools/py scripts/finish_run.py {a.from_run}. `new` stays for theme / process / risk entries and calls without a run")
    seats, run_mode = None, a.run_mode
    model, psha, gaps = a.model, a.prompt_sha, []
    if a.from_run:
        seats, fr_mode = seats_from_run(a.from_run)
        run_mode = run_mode or fr_mode
        m_model, m_sha, m_source = manifest_from_run(a.from_run)
        model = model or m_model
        a.source = a.source or m_source
        psha = psha or m_sha
        if not psha:
            gaps.append("Prompt-SHA: the run manifest records none (run predates G-11); left as a placeholder, "
                        "not back-filled with today's hash")
        if a.p_baseline is None:
            a.p_baseline = baseline_from_run(a.from_run)
        import models
        models.refresh(a.from_run)      # roster and trace are final here: last write of models.json
    # fail fast on bad v2 flags BEFORE an id is claimed
    model = model or (os.environ.get("COMMITTEE_MODEL") or "").strip() or None
    if a.from_run and not model:
        gaps.append("Model: the run manifest records none and neither --model nor COMMITTEE_MODEL is set; "
                    "left as a placeholder")
    if not a.from_run and not psha:
        try:
            from prompt_version import prompt_sha
            psha = prompt_sha()
        except ValueError:
            pass
    probe = ([f"- Horizon-days: {a.horizon_days}"] if a.horizon_days is not None else [])
    probe += [f"- Model: {model}"] if model else []
    probe += [f"- Prompt-SHA: {psha}"] if psha else []
    edge = norm_edge(a.edge) if a.edge else None
    source = norm_source(a.source) if a.source else None
    probe += [f"- Edge: {edge}"] if edge else []
    probe += [f"- Source: {source}"] if source else []
    probe += [f"- Benchmark: {a.benchmark}"] if a.benchmark else []
    probe += [f"- Forecast: {f}" for f in a.forecast or ()]
    if len(a.forecast or ()) > MAX_FORECASTS:
        raise ValueError(f"at most {MAX_FORECASTS} --forecast lines per entry")
    probe += [f"- Trigger: {t}" for t in a.trigger or ()] + [f"- Kill: {k}" for k in a.kill or ()]
    probe += [f"- Run-mode: {run_mode}"] if run_mode else []
    probe += [f"- P-thesis: {a.p_thesis}"] if a.p_thesis is not None else []
    probe += [f"- P-fill: {a.p_fill}"] if a.p_fill is not None else []
    probe += [f"- P-baseline: {a.p_baseline}"] if a.p_baseline is not None else []
    probe += [f"- Scenarios: {a.scenarios}"] if a.scenarios else []
    probe += [f"- Fair-value: {a.fair_value}"] if a.fair_value else []
    bad = parse_machine_v2(probe)["errors"]
    if bad:
        raise ValueError("; ".join(bad))
    os.makedirs(ddir, exist_ok=True)
    title = " ".join(a.title.split())
    dt = now_utc()
    while True:  # exclusive create: two processes in the same second cannot share an id
        dec_id = make_id(dt)
        path = os.path.join(ddir, dec_id + ".md")
        try:
            f = open(path, "x", encoding="utf-8", newline="\n")
        except FileExistsError:
            dt += datetime.timedelta(seconds=1)
            continue
        with f:
            f.write(render(dec_id, dt.strftime("%Y-%m-%d"), title, a.type, a.ticker,
                           a.ref_price, a.stance, a.review_by, a.link, a.horizon_days, a.benchmark,
                           a.trigger or (), a.kill or (), run_mode, seats, a.p_thesis,
                           a.scenarios, a.fair_value, a.user_prior, a.p_fill, a.p_baseline,
                           model, psha, edge, source, tuple(a.forecast or ())))
        break
    out = {"id": dec_id, "path": os.path.relpath(path, os.getcwd()).replace(os.sep, "/"),
           "note": "fill the placeholders, then run: python tools/decision_log.py check"}
    if gaps:
        out["gaps"] = gaps
    jprint(out)


def _legacy_ids(log):
    if not log or not os.path.isfile(log):
        return []
    with open(log, encoding="utf-8", errors="ignore") as f:
        return re.findall(r"(?m)^###\s+(" + DEC_ID_RE + r")\b", f.read())


EXEMPT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "config", "decision_check_exempt.json")


def load_exempt(path=EXEMPT_FILE):
    """{DEC-id: reason} for merged entries whose errors `check` waives (config/decision_check_exempt.json)."""
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return dict(json.load(f).get("exempt", {}))


def check_dir(ddir, log=None, exempt=None, waived=None):
    """Validate decisions/*.md. Returns (n_files, [error strings]).
    Errors of entries listed in `exempt` ({id: reason}; default: config/decision_check_exempt.json)
    are moved to the `waived` list when one is passed, else dropped. An exempt entry present in
    `ddir` that has no errors is reported as a stale exemption."""
    n, errs = _check_dir(ddir, log)
    exempt = load_exempt() if exempt is None else exempt
    if not exempt:
        return n, errs
    kept, hit = [], set()
    for e in errs:
        fid = e.split(".md:", 1)[0] if ".md:" in e else None
        if fid in exempt:
            hit.add(fid)
            if waived is not None:
                waived.append(e)
        else:
            kept.append(e)
    for fid in sorted(exempt):
        if fid not in hit and os.path.isfile(os.path.join(ddir, fid + ".md")):
            kept.append(f"{fid}.md: listed in {os.path.basename(EXEMPT_FILE)} but has no errors; remove the exemption")
    return n, kept


def _check_dir(ddir, log=None):
    errs, seen = [], {}
    names = sorted(os.listdir(ddir)) if os.path.isdir(ddir) else []
    files = [n for n in names if n not in (".gitkeep", "LESSONS.md", "LESSON_EVENTS.md")]
    legacy = set(_legacy_ids(log))
    for fn in files:
        if not fn.endswith(".md") or not _NEW_ID.match(fn[:-3]):
            errs.append(f"{fn}: not named DEC-YYYYMMDD-HHMMSS.md")
            continue
        fid = fn[:-3]
        with open(os.path.join(ddir, fn), encoding="utf-8") as f:
            lines = f.read().splitlines()
        heads = [(i, m) for i, m in ((i, _HDR.match(ln)) for i, ln in enumerate(lines)) if m]
        if len(heads) != 1:
            errs.append(f"{fn}: expected exactly 1 '### ' entry header, found {len(heads)}")
            continue
        i0, m = heads[0]
        hid, hdate, htitle = m.group(1), m.group(2), m.group(3)
        if hid != fid:
            errs.append(f"{fn}: header id {hid} != filename id {fid}")
        if not _NEW_ID.match(hid):
            errs.append(f"{fn}: header id {hid!r} is not DEC-YYYYMMDD-HHMMSS")
        else:
            d = _NEW_ID.match(hid)
            iso = f"{d.group(1)}-{d.group(2)}-{d.group(3)}"
            try:
                datetime.datetime(*(int(x) for x in d.groups()))
            except ValueError:
                errs.append(f"{fn}: {hid} is not a valid timestamp")
            if hdate != iso:
                errs.append(f"{fn}: header date {hdate} != id date {iso}")
        tm = re.search(r"\((\w[\w-]*)\)\s*$", htitle)
        typ = tm.group(1) if tm else None
        if typ not in TYPES:
            errs.append(f"{fn}: header must end with (type), type in {'/'.join(TYPES)}; got {typ!r}")
        if hid in seen or hid in legacy:
            errs.append(f"{fn}: duplicate id {hid} (also in {seen.get(hid, 'DECISION_LOG.md')})")
        seen.setdefault(hid, fn)

        fields, order = {}, []
        for ln in lines[i0 + 1:]:
            fm = re.match(r"^-\s+(Ticker\(s\)|Ref-price|Stance|Review-by|Decision|Rationale|Context|"
                          r"Agents/Tools|Kill / invalidation|Outcome|Link|Horizon-days|Benchmark|Trigger|"
                          r"Kill|Run-mode|Model|Prompt-SHA|Edge|Source|Forecast|Forecast-result|Seats|P-thesis|P-fill|P-baseline|Scenarios|Fair-value|User-prior|Hold-size|Re-underwrite):\s*(.*)$", ln)
            if fm:
                fields.setdefault(fm.group(1), fm.group(2).strip())
                order.append(fm.group(1))
        missing = [k for k in _REQUIRED if k not in fields]
        if missing:
            errs.append(f"{fn}: missing machine lines {missing}")
        else:
            pos = [order.index(k) for k in _MACHINE]
            if pos != sorted(pos) or (("Decision" in order) and order.index("Decision") < max(pos)):
                errs.append(f"{fn}: machine lines must be Ticker(s), Ref-price, Stance, Review-by (in order) before Decision")
        market = typ != "process"
        for k in _MACHINE:
            v = fields.get(k)
            if v is None:
                continue
            if v.startswith("<"):
                errs.append(f"{fn}: {k} is still a placeholder")
            elif market and not v:
                errs.append(f"{fn}: {k} is empty")
        st = fields.get("Stance", "")
        if st and not st.startswith("<") and not _STANCE.match(st):
            errs.append(f"{fn}: Stance must START with a bare token from {'/'.join(STANCE_TOKENS)}; got {st[:40]!r}")
        rb = fields.get("Review-by", "")
        if rb and not rb.startswith("<"):
            try:
                datetime.date.fromisoformat(rb)
            except ValueError:
                errs.append(f"{fn}: Review-by must be YYYY-MM-DD; got {rb!r}")
        errs.extend(_check_v2(fn, fid, typ, lines[i0 + 1:], fields, order))
    return len(files), errs


def _check_v2(fn, fid, typ, body, fields, order):
    """v2 machine lines + Outcome token. Before MACHINE_V2_FROM v2 lines are optional (but must
    parse if present); at/after it thesis/trade entries need Horizon-days + Run-mode, WAIT-FOR needs
    >=1 Trigger, BUY/ADD/HOLD need >=1 Kill, and Outcome must start with an allowed token."""
    errs = []
    tks = [t for t in re.split(r"[,;\s]+", fields.get("Ticker(s)", "")) if t]
    v2 = parse_machine_v2(body)
    errs += [f"{fn}: {e}" for e in v2["errors"]]
    present = [k for k in order if k in _V2]
    if present and "Review-by" in order and "Decision" in order:
        lo, hi = order.index("Review-by"), order.index("Decision")
        if any(not lo < i < hi for i, k in enumerate(order) if k in _V2):
            errs.append(f"{fn}: v2 lines ({'/'.join(sorted(set(present)))}) must sit after Review-by and before Decision")
    errs += _check_forecasts(fn, fid, v2, fields)
    if not (_NEW_ID.match(fid) and fid >= MACHINE_V2_FROM):
        return errs
    if typ in ("thesis", "trade"):
        if v2["horizon_days"] is None and not any("Horizon-days" in e for e in v2["errors"]):
            errs.append(f"{fn}: Horizon-days (int 1..3650) required from {MACHINE_V2_FROM}")
        if v2["run_mode"] is None and not any("Run-mode" in e for e in v2["errors"]):
            errs.append(f"{fn}: Run-mode ({'/'.join(RUN_MODES)}) required from {MACHINE_V2_FROM}")
        tok = _STANCE.match(fields.get("Stance", ""))
        st = tok.group(0) if tok else None
        if st == "WAIT-FOR" and not v2["triggers"]:
            errs.append(f"{fn}: Stance WAIT-FOR requires at least one '- Trigger:' line")
        if st in ("BUY", "ADD", "HOLD") and not v2["kills"]:
            errs.append(f"{fn}: Stance {st} requires at least one '- Kill:' line")
        if st == "HOLD" and fid >= HOLD_HURDLE_FROM:
            if v2["hold_size_pct"] is None and not any("Hold-size" in e for e in v2["errors"]):
                errs.append(f"{fn}: Stance HOLD requires '- Hold-size: <n>% NAV' (the size you would buy today; "
                            f"0% NAV if none) from {HOLD_HURDLE_FROM}")
            ru = v2["re_underwrite"]
            if ru is None and not any("Re-underwrite" in e for e in v2["errors"]):
                errs.append(f"{fn}: Stance HOLD requires '- Re-underwrite: YYYY-MM-DD' from {HOLD_HURDLE_FROM}")
            elif ru is not None:
                try:
                    d0 = datetime.date.fromisoformat(f"{fid[4:8]}-{fid[8:10]}-{fid[10:12]}")
                    gap = (datetime.date.fromisoformat(ru) - d0).days
                except ValueError:
                    gap = None
                if gap is None or not 1 <= gap <= HOLD_REUNDERWRITE_MAX_DAYS:
                    errs.append(f"{fn}: Re-underwrite must be a real date 1..{HOLD_REUNDERWRITE_MAX_DAYS} days after the entry; got {ru!r}")
    if fid >= MACHINE_V4_FROM and typ in ("thesis", "trade"):
        for key, field, label in (("model", "Model", "Model"), ("prompt_sha", "Prompt-SHA", "Prompt-SHA")):
            if v2[key] is None:
                if not any(label in e for e in v2["errors"]):
                    errs.append(f"{fn}: {label} required from {MACHINE_V4_FROM} (a value, or none with Run-mode none)")
            elif v2[key] == "none" and v2["run_mode"] in ("committee", "simulated"):
                errs.append(f"{fn}: {label} none is only allowed with Run-mode none (Run-mode is {v2['run_mode']})")
        for key, label, vals in (("edge", "Edge", EDGE_TYPES), ("source", "Source", SOURCES)):
            if v2[key] is None and not any(e.startswith(label) for e in v2["errors"]):
                errs.append(f"{fn}: {label} ({'/'.join(vals)}) required from {MACHINE_V4_FROM}")
    if fid >= MACHINE_V4_FROM and typ in ("thesis", "trade"):
        tok = _STANCE.match(fields.get("Stance", ""))
        if (tok.group(0) if tok else None) in _P_REQUIRED and not v2["forecasts"] \
                and not any(e.startswith("Forecast") or e.startswith("duplicate Forecast") for e in v2["errors"]):
            errs.append(f"{fn}: a Stance with a P-thesis needs 1 to {MAX_FORECASTS} '- Forecast:' lines "
                        f"from {MACHINE_V4_FROM}")
    if fid >= MACHINE_V3_FROM and typ in ("thesis", "trade"):
        tok = _STANCE.match(fields.get("Stance", ""))
        st = tok.group(0) if tok else None
        if st in _P_REQUIRED and v2["p_thesis"] is None and not any("P-thesis" in e for e in v2["errors"]):
            errs.append(f"{fn}: Stance {st} requires '- P-thesis: <0-1>' from {MACHINE_V3_FROM}")
        if (fid >= P12M_FROM and st == "WAIT-FOR" and any(t["kind"] == "price" for t in v2["triggers"])
                and v2["p_fill"] is None and not any("P-fill" in e for e in v2["errors"])):
            errs.append(f"{fn}: Stance WAIT-FOR with a price Trigger requires '- P-fill: <0-1>' "
                        f"(P a Trigger fires within {FILL_WINDOW_DAYS}d) from {P12M_FROM}")
        if len(tks) == 1 and tks[0] != "BOOK":
            for label, ccy in (("Scenarios", v2["scenario_ccy"]),
                               ("Fair-value", (v2["fair_value"] or {}).get("ccy"))):
                if ccy and quote_units(tks[0]) and not ccy_matches(ccy, tks[0]):
                    errs.append(f"{fn}: {label} currency {ccy} does not match how {tks[0]} is quoted "
                                f"(use {quote_units(tks[0])})")
    if _NEW_ID.match(fid) and fid >= SEMANTIC_FROM:
        listed = {t.upper() for t in re.split(r"[,;\s]+", fields.get("Ticker(s)", "")) if t}
        entry_d = f"{fid[4:8]}-{fid[8:10]}-{fid[10:12]}"
        for ln in v2["triggers"] + v2["kills"]:
            if ln["kind"] != "price":
                continue
            if quote_units(ln["ticker"]) and not ccy_matches(ln["ccy"], ln["ticker"]):
                errs.append(f"{fn}: line {ln['raw']!r}: currency {ln['ccy']} does not match how {ln['ticker']} "
                            f"is quoted (use {quote_units(ln['ticker'])})")
            if ln["ticker"].upper() not in listed:
                errs.append(f"{fn}: line {ln['raw']!r}: {ln['ticker']} is not listed in Ticker(s)")
            if ln.get("after") and ln["after"] < entry_d:
                errs.append(f"{fn}: line {ln['raw']!r}: after: {ln['after']} is before the entry date {entry_d}")
    oc = fields.get("Outcome")
    if oc is not None and not outcome_valid(oc):
        errs.append(f"{fn}: Outcome must start with {' | '.join(OUTCOME_TOKENS)} | superseded:<DEC id>; got {oc[:40]!r}")
    return errs


def _check_forecasts(fn, fid, v2, fields):
    """G-10 rules for every entry that carries Forecast / Forecast-result lines (the lines themselves are
    parsed by decision_scoring; their grammar errors are already in v2['errors'])."""
    errs = []
    fcs, results = v2["forecasts"], v2["forecast_results"]
    if not fcs and not results:
        return errs
    entry_d = datetime.date(int(fid[4:8]), int(fid[8:10]), int(fid[10:12]))
    if len(fcs) > MAX_FORECASTS:
        errs.append(f"{fn}: at most {MAX_FORECASTS} Forecast lines per entry; found {len(fcs)}")
    tks = [t for t in re.split(r"[,;\s]+", fields.get("Ticker(s)", "")) if t and t != "BOOK"]
    for f in fcs:
        by = datetime.date.fromisoformat(f["by"])
        if not entry_d < by <= entry_d + datetime.timedelta(days=FORECAST_MAX_DAYS):
            errs.append(f"{fn}: Forecast {f['id']} by {f['by']} must be after the entry date and at most "
                        f"{FORECAST_MAX_DAYS} days after it")
        if f["kind"] == "excess" and (len(tks) != 1 or v2["benchmark"] is None):
            errs.append(f"{fn}: Forecast {f['id']} 'excess' needs exactly one non-BOOK ticker and a Benchmark line")
    by_id = {f["id"]: f for f in fcs}
    for rid, r in results.items():
        f = by_id.get(rid)
        if f is None:
            errs.append(f"{fn}: Forecast-result {rid} names no Forecast line")
        elif f["kind"] == "excess":
            errs.append(f"{fn}: Forecast-result {rid} is on an 'excess' forecast; prices resolve it, not a result line")
        if datetime.date.fromisoformat(r["date"]) < entry_d:
            errs.append(f"{fn}: Forecast-result {rid} date {r['date']} is before the entry date {entry_d.isoformat()}")
    return errs


def cmd_check(a):
    waived = []
    n, errs = check_dir(a.dir, a.log, waived=waived)
    # Key order matters: a reader of only the last lines must see the errors and the verdict, not waived
    # messages, which look like failures.
    jprint({"ok": not errs, "checked": n, "dir": a.dir, "waived": waived, "errors": errs,
            "summary": f"{'FAILED' if errs else 'ok'}: {len(errs)} error{'' if len(errs) == 1 else 's'}, "
                       f"{len(waived)} waived, {n} checked"})
    if errs:
        sys.exit(1)


def cmd_list(a):
    import decision_scoring
    # parse_log reads decisions/ beside a log path; honour an explicit --dir by parsing it directly
    rows = []
    if os.path.isdir(a.dir):
        for fn in os.listdir(a.dir):
            if fn.endswith(".md"):
                with open(os.path.join(a.dir, fn), encoding="utf-8") as f:
                    rows.extend(decision_scoring._parse_lines(f.read().splitlines()))
    rows.sort(key=lambda e: e["id"], reverse=True)
    out = [{"id": e["id"], "date": e["date"], "type": e.get("type"), "title": e["title"],
            "stance": decision_scoring.stance_token(e.get("stance_raw")),
            "outcome": (e.get("outcome_raw") or "").split(" ")[0] or None} for e in rows]
    if a.json:
        jprint(out)
        return
    for r in out:
        print(f"{r['id']}  {r['type'] or '-':8s} {r['stance'] or '-':9s} {r['outcome'] or '-':8s} {r['title'][:80]}")


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", default=default_dir(), help="decisions/ directory")
    common.add_argument("--log", default=default_log(), help="legacy DECISION_LOG.md (id-uniqueness check)")
    ap = argparse.ArgumentParser(description="Decision log: timestamp ids, one file per entry")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("next-id", parents=[common], help="print a free id (does not claim it)")

    p = sub.add_parser("new", parents=[common], help="allocate an id and write decisions/<ID>.md")
    p.add_argument("--type", required=True, choices=TYPES)
    p.add_argument("--title", required=True)
    p.add_argument("--ticker")
    p.add_argument("--ref-price")
    p.add_argument("--stance")
    p.add_argument("--review-by")
    p.add_argument("--link")
    p.add_argument("--horizon-days", type=int, help="1..3650; scoring horizon from the entry date")
    p.add_argument("--benchmark", help="yahoo symbol for excess return (default SPY at scoring time)")
    p.add_argument("--trigger", action="append",
                   help="'<TICKER> <close|weekly-close> <op> <num> <CCY> -> TOKEN [| after: YYYY-MM-DD] [| requires: tok, tok]' "
                        "or 'event: <text>' (repeatable)")
    p.add_argument("--kill", action="append",
                   help="'<TICKER> <close|weekly-close> <op> <num> <CCY> [| after: YYYY-MM-DD] [| requires: tok, tok]' "
                        "or 'event: <text>' (repeatable)")
    p.add_argument("--p-thesis", type=float,
                   help="0..1: P(the name's GBP return beats the Benchmark over the 365 days from the entry "
                        "date; AVOID/SELL/EXIT/TRIM/PASS: underperforms). From DEC-20261116 on this is "
                        "resolved at day 365 whatever --horizon-days says")
    p.add_argument("--p-fill", type=float,
                   help="0..1: P(at least one price Trigger fires within 90 days of the entry date); "
                        "required for WAIT-FOR entries with a price Trigger from DEC-20261116 on")
    p.add_argument("--p-baseline", type=float,
                   help="0..1: single-shot model forecast of the same 12-month event as --p-thesis; "
                        "--from-run prefills it from <run>/baseline.json key p_thesis when present")
    p.add_argument("--scenarios", help="'bull 171 (0.25) | base 128 (0.45) | bear 87 (0.30) EUR'")
    p.add_argument("--fair-value", help="'<p25> / <p50> / <p75> <CCY>'")
    p.add_argument("--user-prior", help="what the user asked or leaned toward (sycophancy audit)")
    p.add_argument("--run-mode", choices=RUN_MODES)
    p.add_argument("--model", help="model id that ran the committee (e.g. claude-opus-5-5; none if Run-mode none); "
                                   "default: --from-run manifest `model`, then env COMMITTEE_MODEL")
    p.add_argument("--prompt-sha", help="prompt hash (tools/prompt_version.py); default: --from-run manifest "
                                        "`prompt_sha`, or the current hash when there is no --from-run")
    p.add_argument("--edge", help="kind of edge the call claims: " + " | ".join(EDGE_TYPES)
                                  + " (`behavioral` accepted)")
    p.add_argument("--source", help="where the idea came from: " + " | ".join(SOURCES)
                                    + "; default: --from-run manifest `source`")
    p.add_argument("--forecast", action="append",
                   help="'F1 | P 0.55 | by YYYY-MM-DD | <observable>' (repeatable, at most 3): `excess > 0` is "
                        "machine-resolved against the Benchmark, any other text is resolved by hand")
    p.add_argument("--from-run", help="run folder: prefill Seats + Run-mode from verdicts.json / run_manifest.json, "
                                      "and P-baseline from baseline.json (key p_thesis) when that file exists")

    sub.add_parser("check", parents=[common], help="validate decisions/*.md; non-zero exit on failure")
    p = sub.add_parser("list", parents=[common], help="newest-first listing")
    p.add_argument("--json", action="store_true")

    a = ap.parse_args()
    if a.cmd == "next-id":
        print(next_id(a.dir))
    elif a.cmd == "new":
        cmd_new(a)
    elif a.cmd == "check":
        cmd_check(a)
    else:
        cmd_list(a)


if __name__ == "__main__":
    main_guard(main)
