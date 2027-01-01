"""Decision entries from data: <run>/decision.json -> decisions/DEC-YYYYMMDD-HHMMSS.md.

A run states its decision as plain fields; this module writes the entry, so its line grammar, order and ids
are never typed by a model. config/decision.example.json shows every field. scripts/finish_run.py is the
command that runs it (and scripts/contract_check.py calls `verify` in CI):

  python decision_entry.py validate <run_dir>                 every problem, by field; writes nothing
  python decision_entry.py verify <run_dir> [--dir decisions] the entry on disk is the one the data gives

Trigger / kill: {"ticker", "close": "daily"|"weekly", "op": "<="|">="|"<"|">", "level", "ccy",
"action" (triggers only), "after", "requires": [...]} for a price the watcher can evaluate, or
{"event": "<text, with an ISO date when there is one>"} for anything else. A price joined to another
condition is a price line with `requires`, or an event.
Forecast: {"p", "by", "excess": ">0"|"<0"} or {"p", "by", "event": "<observable>"}; ids F1.. are assigned.
A run that decides several names puts one object per name in {"schema": 1, "decisions": [...], "run": {...}}.
Theme, process and risk entries are not a run's call: log those with decision_log.py new, as before.
Model, Prompt-SHA, Run-mode, Source, Seats and the baseline probability come from the run's own files.
Exit code: 0 ok, 1 any problem.
"""
import argparse
import datetime
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import decision_log as dl  # noqa: E402
import verdicts  # noqa: E402
from common import jprint, main_guard  # noqa: E402
from vocab import DECISION_TOKENS  # noqa: E402

FILE = "decision.json"
SCHEMA = 1
# Run folders dated strictly after this state their decision in decision.json; the entry is generated.
DATA_FROM = "2026-12-23"
REQUIRED = ("title", "ticker", "ref_price", "stance", "review_by", "horizon_days", "benchmark", "edge",
            "call", "rationale", "context", "agents_tools", "invalidation")
OPTIONAL = ("schema", "stance_detail", "p_thesis", "p_fill", "p_baseline", "scenarios", "fair_value", "user_prior",
            "triggers", "kills", "forecasts", "run", "hold_size_pct", "re_underwrite")
RUN_KEYS = ("request_type", "profile", "mode", "platform", "preset", "model", "source", "roster")
PRICE_KEYS = {"ticker", "close", "op", "level", "ccy", "action", "after", "requires"}
SERIES = {"daily": "close", "weekly": "weekly-close"}
RUN_LINK = re.compile(r"theses/([A-Za-z0-9._-]+)/")


class DataError(ValueError):
    """decision.json cannot become an entry. `problems` lists every reason, each naming its field."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def needs_data(run):
    """True when the run folder (name or path) is dated after DATA_FROM."""
    m = re.match(r"\d{4}-\d{2}-\d{2}", os.path.basename(os.path.normpath(run)))
    return bool(m and m.group(0) > DATA_FROM)


def load(run_dir):
    path = os.path.join(run_dir, FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise DataError([f"no {FILE} in {run_dir}: start from config/decision.example.json"]) from None
    except (OSError, ValueError) as e:
        raise DataError([f"{FILE} is unreadable: {e}"]) from None
    if not isinstance(data, dict):
        raise DataError([f"{FILE} must be one JSON object"])
    return data


def entries(data):
    """The decision objects in the file, in order: the `decisions` list, or the file itself."""
    if "decisions" not in data:
        return [data]
    rows, extra = data["decisions"], sorted(k for k in data if not k.startswith("_") and k not in ("schema", "decisions", "run"))
    if extra:
        raise DataError([f"{k}: belongs inside each object of `decisions`" for k in extra])
    if not isinstance(rows, list) or not rows or not all(isinstance(x, dict) for x in rows):
        raise DataError(["decisions: needs a list of objects, one per name"])
    names = [str(x.get("ticker")) for x in rows]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise DataError([f"decisions: more than one object for {', '.join(dup)}"])
    return rows


def all_fields(data):
    """fields() of every decision in the file. Raises DataError with every problem in every object."""
    rows, out, problems = entries(data), [], []
    for i, row in enumerate(rows):
        try:
            out.append(fields(row))
        except DataError as e:
            problems += [f"decisions[{i}].{p}" if len(rows) > 1 else p for p in e.problems]
    if problems:
        raise DataError(problems)
    return out


def ids(man, kws):
    """The id already allocated to each decision, or None: `dec_ids` by ticker, or `dec_id` for a single one."""
    if len(kws) == 1:
        return [man.get("dec_id")]
    by = man.get("dec_ids") if isinstance(man.get("dec_ids"), dict) else {}
    return [by.get(kw["ticker"]) for kw in kws]


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 1e15


def _fmt(x):
    """A plain decimal, never an exponent: 122 -> '122', 0.6 -> '0.6'."""
    return str(x) if isinstance(x, int) else f"{x:.8f}".rstrip("0").rstrip(".")


def _line(x):
    """One line of text: a newline inside a field can never start a new entry line."""
    return " ".join(str(x).split())


class _Reader:
    """Collects every problem instead of stopping at the first."""

    def __init__(self):
        self.problems = []

    def bad(self, field, why):
        self.problems.append(f"{field}: {why}")

    def text(self, d, key, field=None, required=True):
        v = d.get(key)
        if isinstance(v, str) and v.strip():
            if v.strip().startswith("<"):
                self.bad(field or key, f"still a placeholder ({_line(v)[:40]!r})")
            return _line(v)
        if v is None and not required:
            return None
        self.bad(field or key, "needs non-empty text")
        return None

    def number(self, d, key, field):
        v = d.get(key)
        if not _num(v):
            self.bad(field, f"needs a number, got {v!r}")
            return None
        return _fmt(v)

    def prob(self, d, key, field, required=False):
        v = d.get(key)
        if v is None and not required:
            return None
        if not _num(v) or not 0 <= v <= 1:
            self.bad(field, f"needs a probability from 0 to 1, got {v!r}")
            return None
        return v

    def day(self, d, key, field):
        v = d.get(key)
        try:
            return datetime.date.fromisoformat(v if isinstance(v, str) and len(v) == 10 else "").isoformat()
        except ValueError:
            self.bad(field, f"needs a date as YYYY-MM-DD, got {v!r}")
            return None

    def condition(self, c, field, is_trigger):
        if not isinstance(c, dict):
            self.bad(field, "needs an object: a price condition or {\"event\": \"...\"}")
            return None
        if "event" in c:
            if set(c) - {"event"}:
                self.bad(field, f"an event takes no other key, got {sorted(set(c) - {'event'})}")
            t = self.text(c, "event", f"{field}.event")
            return f"event: {t}" if t else None
        extra = set(c) - PRICE_KEYS
        if extra:
            self.bad(field, f"unknown key(s) {sorted(extra)}")
        ticker, ccy = self.text(c, "ticker", f"{field}.ticker"), self.text(c, "ccy", f"{field}.ccy")
        level = self.number(c, "level", f"{field}.level")
        if c.get("close") not in SERIES:
            self.bad(f"{field}.close", f"needs daily or weekly, got {c.get('close')!r}")
        if c.get("op") not in ("<=", ">=", "<", ">"):
            self.bad(f"{field}.op", f"needs <=, >=, < or >, got {c.get('op')!r}")
        line = f"{ticker} {SERIES.get(c.get('close'))} {c.get('op')} {level} {ccy}"
        if c.get("action") is not None:
            if not is_trigger:
                self.bad(f"{field}.action", "a kill takes no action")
            elif c["action"] not in DECISION_TOKENS:
                self.bad(f"{field}.action", f"needs one of {'/'.join(DECISION_TOKENS)}, got {c['action']!r}")
            line += f" -> {c['action']}"
        if c.get("after") is not None:
            line += f" | after: {self.day(c, 'after', f'{field}.after')}"
        if c.get("requires"):
            req = c["requires"]
            if not isinstance(req, list) or not all(isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_.\-]+", t) for t in req):
                self.bad(f"{field}.requires", "needs a list of short tokens such as \"halt-adds-lift\"; put prose in an event")
            else:
                line += f" | requires: {', '.join(req)}"
        return line

    def forecast(self, f, i):
        field = f"forecasts[{i}]"
        if not isinstance(f, dict) or ("excess" in f) == ("event" in f):
            self.bad(field, "needs p, by, and exactly one of excess or event")
            return None
        if set(f) - {"p", "by", "excess", "event"}:
            self.bad(field, f"unknown key(s) {sorted(set(f) - {'p', 'by', 'excess', 'event'})}")
        p, by = self.prob(f, "p", f"{field}.p", required=True), self.day(f, "by", f"{field}.by")
        if "excess" in f:
            x = str(f["excess"]).replace(" ", "")
            if x not in (">0", "<0"):
                self.bad(f"{field}.excess", f"needs \">0\" or \"<0\", got {f['excess']!r}")
            obs = f"excess {x[:1]} 0"
        else:
            obs = self.text(f, "event", f"{field}.event")
        return None if p is None else f"F{i + 1} | P {_fmt(p)} | by {by} | {obs}"


def fields(data):
    """decision.json -> render() keyword arguments. Raises DataError with every problem found."""
    r = _Reader()
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    for k in sorted(set(data) - set(REQUIRED) - set(OPTIONAL)):
        r.bad(k, "unknown field (see config/decision.example.json)")
    if data.get("schema", SCHEMA) != SCHEMA:
        r.bad("schema", f"needs {SCHEMA}, got {data['schema']!r}")
    out = {k: r.text(data, k) for k in ("title", "ticker", "benchmark", "edge")}
    if re.search(r"\((\w[\w-]*)\)\s*$", out["title"] or ""):
        r.bad("title", "must not end in (parentheses); the entry type is added there")
    rp = data.get("ref_price")
    if isinstance(rp, dict):
        out["ref_price"] = f"{r.number(rp, 'price', 'ref_price.price')} {r.text(rp, 'ccy', 'ref_price.ccy')}"
    else:
        r.bad("ref_price", "needs {\"price\": number, \"ccy\": \"USD\"}")
    if data.get("stance") not in DECISION_TOKENS:
        r.bad("stance", f"needs exactly one of {'/'.join(DECISION_TOKENS)} (detail goes in stance_detail), got {data.get('stance')!r}")
    out["stance"] = " ".join(x for x in (str(data.get("stance")), r.text(data, "stance_detail", required=False)) if x)
    out["review_by"] = r.day(data, "review_by", "review_by")
    hd = data.get("horizon_days")
    if not isinstance(hd, int) or isinstance(hd, bool) or not 1 <= hd <= 3650:
        r.bad("horizon_days", f"needs a whole number from 1 to 3650, got {hd!r}")
    out["horizon_days"] = hd
    for k in ("p_thesis", "p_fill", "p_baseline"):
        out[k] = r.prob(data, k, k)
    if data.get("stance") == "HOLD" or "hold_size_pct" in data:
        hs = data.get("hold_size_pct")
        if isinstance(hs, (int, float)) and not isinstance(hs, bool) and hs >= 0:
            out["hold_size_pct"] = hs
        else:
            r.bad("hold_size_pct", f"needs the % of NAV you would buy today (0 if none), got {hs!r}")
    if data.get("stance") == "HOLD" or "re_underwrite" in data:
        out["re_underwrite"] = r.day(data, "re_underwrite", "re_underwrite")
    sc = data.get("scenarios")
    if sc is not None:
        names = [n for n in ("bull", "base", "bear") if isinstance(sc, dict) and isinstance(sc.get(n), dict)]
        if len(names) != 3:
            r.bad("scenarios", "needs bull, base and bear, each {\"target\", \"p\"}, and ccy")
        else:
            rows = [f"{n} {r.number(sc[n], 'target', f'scenarios.{n}.target')} "
                    f"({_fmt(r.prob(sc[n], 'p', f'scenarios.{n}.p', required=True) or 0)})" for n in names]
            out["scenarios"] = " | ".join(rows) + f" {r.text(sc, 'ccy', 'scenarios.ccy')}"
    fv = data.get("fair_value")
    if fv is not None:
        if not isinstance(fv, dict):
            r.bad("fair_value", "needs {\"p25\", \"p50\", \"p75\", \"ccy\"}")
        else:
            out["fair_value"] = " / ".join(str(r.number(fv, k, f"fair_value.{k}")) for k in ("p25", "p50", "p75")) \
                + f" {r.text(fv, 'ccy', 'fair_value.ccy')}"
    out["user_prior"] = r.text(data, "user_prior", required=False)
    for key in ("triggers", "kills", "forecasts"):
        rows = data.get(key) or []
        if not isinstance(rows, list):
            r.bad(key, "needs a list")
            rows = []
        out[key] = [r.forecast(x, i) if key == "forecasts" else r.condition(x, f"{key}[{i}]", key == "triggers")
                    for i, x in enumerate(rows)]
    why = data.get("rationale")
    if not isinstance(why, list) or not why or not all(isinstance(x, str) and x.strip() for x in why):
        r.bad("rationale", "needs a list of one-line reasons")
        why = []
    out["prose"] = {"call": r.text(data, "call"), "rationale": [_line(x) for x in why], "context": r.text(data, "context"),
                    "agents_tools": r.text(data, "agents_tools"), "invalidation": r.text(data, "invalidation")}
    if r.problems:
        raise DataError(r.problems)
    return out


def build(run_dir, dec_id, kw):
    """The full entry text for `dec_id` from one fields() result, or DataError. Checked with decision_log's own rules
    before it is returned."""
    kw = dict(kw)
    man = verdicts._load_manifest(run_dir)
    if man is None:
        raise DataError(["run_manifest.json is missing or not the scaffold's (scripts/finish_run.py builds it from the "
                         f"`run` block of {FILE})"])
    seats, mode = dl.seats_from_run(run_dir)
    model, sha, source = dl.manifest_from_run(run_dir)
    if kw["p_baseline"] is None:
        kw["p_baseline"] = dl.baseline_from_run(run_dir)
    if not dl._NEW_ID.match(dec_id or ""):
        raise DataError([f"dec_id {dec_id!r} is not DEC-YYYYMMDD-HHMMSS"])
    kw["edge"] = dl.norm_edge(kw["edge"])
    date = f"{dec_id[4:8]}-{dec_id[8:10]}-{dec_id[10:12]}"
    text = dl.render(dec_id, date, kw.pop("title"), "thesis", link=f"theses/{os.path.basename(os.path.normpath(run_dir))}/THESIS.md",
                     run_mode=mode, seats=seats, model=model, prompt_sha=sha, source=source, **kw)
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, dec_id + ".md"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        _n, errs = dl._check_dir(tmp)
    if errs:
        raise DataError([e.split(".md: ", 1)[-1] for e in errs])
    return text


def frozen_part(text):
    """The entry without the lines that may change after the merge (its outcome and event results)."""
    return [ln for ln in text.replace("\r\n", "\n").split("\n") if not ln.startswith(("- Outcome:", "- Forecast-result:"))]


def verify(run_dir, ddir):
    """([ids], [problems]): no problems when every generated entry on disk is exactly what the data gives."""
    found, problems = [], []
    try:
        man = verdicts._load_manifest(run_dir) or {}
        kws = all_fields(load(run_dir))
        for dec_id, kw in zip(ids(man, kws), kws, strict=True):
            found.append(dec_id)
            problems += _verify_one(run_dir, ddir, dec_id, kw)
    except DataError as e:
        problems += e.problems
    except ValueError as e:
        problems.append(str(e))
    return found, problems


def _verify_one(run_dir, ddir, dec_id, kw):
    if not dec_id:
        return [f"no entry has been generated for {kw['ticker']}: run scripts/finish_run.py"]
    text = build(run_dir, dec_id, kw)
    path = os.path.join(ddir, f"{dec_id}.md")
    if not os.path.isfile(path):
        return [f"decisions/{dec_id}.md is missing: run scripts/finish_run.py"]
    with open(path, encoding="utf-8") as fh:
        have = fh.read()
    want, got = frozen_part(text), frozen_part(have)
    if want == got:
        return []
    i = next((i for i, (a, b) in enumerate(zip(want, got, strict=False)) if a != b), min(len(want), len(got)))
    return [f"decisions/{dec_id}.md line {i + 1} is not what {FILE} gives: run scripts/finish_run.py, never edit the entry"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("validate", "verify"):
        p = sub.add_parser(name)
        p.add_argument("run_dir")
        p.add_argument("--dir", default=dl.default_dir(), help="decisions/ directory")
    a = ap.parse_args()
    found, problems = [], []
    if a.cmd == "verify":
        found, problems = verify(a.run_dir, a.dir)
    else:
        try:
            all_fields(load(a.run_dir))
        except DataError as e:
            problems = e.problems
    jprint({"ok": not problems, "run": os.path.basename(os.path.normpath(a.run_dir)), "ids": found, "errors": problems})
    if problems:
        sys.exit(1)


if __name__ == "__main__":
    main_guard(main)
