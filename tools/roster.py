#!/usr/bin/env python3
"""Roster planner: which seats a run spawns, and why, from config/roster.json.

  python tools/roster.py plan <run> [--input k=v ...] [--force seat:reason ...] [--exclude seat:reason ...]
                                    [--type T] [--profile P] [--write]
  python tools/roster.py redteam <run> --draft <TOKEN> [--write]
  python tools/roster.py explain [--type T]

`plan` reads run_manifest.json (request type, profile), the pack files at the run root and the
digest's neutral question, then evaluates each lens rule of the request type: a rule reads a pack
field or a CIO input (--input playbook=semis, --input governance_event=true). A rule whose field or
input is missing is UNKNOWN, not false: the lens is not spawned and `needs_input` names the input
that would decide it. Lenses that fire are kept up to the profile's lens budget (quick 0, standard 3,
deep 5), instrument lenses first, then in roster.json order; the rest are `over_budget`. Forced seats
(--force) join whatever the budget, excluded seats (--exclude) leave, and both are recorded with
their reason. `--write` stores roster.{core, voting, overlays, redteam, models, plan} in
run_manifest.json, which `verdicts.py lint` / `tally` and the quorum check read.

`redteam` sets roster.redteam once the draft call is known (step 4): the adversarial seat opposite
the draft, plus redteam-tail and quant-researcher-r2 (standard / deep), plus cro-postdraft on a
BUY / ADD single-equity draft or any portfolio-action run.
"""
import argparse
import datetime
import functools
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402
import models as models_cfg  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b,
        "<=": lambda a, b: a <= b, "==": lambda a, b: a == b, "in": lambda a, b: a in b}


@functools.lru_cache(maxsize=None)
def config(path=None):
    with open(path or os.path.join(ROOT, "config", "roster.json"), encoding="utf-8") as fh:
        return json.load(fh)


def canonical_type(t):
    """Request type -> roster.json key ('commodity' -> 'macro-theme'); None -> 'single-equity'."""
    rt = config()["request_types"]
    t = (t or "single-equity").strip().lower()
    if t in rt:
        return t
    for k, v in rt.items():
        if t in v.get("aliases", []):
            return k
    raise ValueError(f"unknown request type {t!r}; one of {', '.join(rt)} (or an alias)")


def all_seats():
    """Every seat name roster.json knows (the 40 personas)."""
    return sorted(config()["seats"])


def core_seats(request_type="single-equity"):
    return list(config()["request_types"][canonical_type(request_type)]["core"])


def _get(obj, dotted):
    for part in dotted.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return None
        obj = obj[part]
    return obj


def _coerce(v):
    s = str(v).strip()
    if s.lower() in ("true", "yes", "y"):
        return True
    if s.lower() in ("false", "no", "n"):
        return False
    try:
        return float(s)
    except ValueError:
        return s.lower()


_HORIZON = re.compile(r"over\s+(?:a\s+)?(\d+(?:\.\d+)?)\s*(?:[-–]\s*\d+(?:\.\d+)?)?\s*\+?\s*[- ]?(month|year|week)s?",
                      re.I)


def question(run_dir):
    """The neutral question from SHARED_DIGEST.md (the first 'Evaluate ...' sentence), or None."""
    p = os.path.join(run_dir, "SHARED_DIGEST.md")
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            s = re.sub(r"^[\s>*#_-]*(?:\*\*)?(?:the\s+)?question(?:\s*\(neutral\))?:?(?:\*\*)?:?\s*", "", ln.strip(),
                       flags=re.I)
            if s.lower().startswith("evaluate "):
                return s
    return None


def horizon_months(q):
    """Lower bound of the horizon in the question, in months ('over 6-18 months' -> 6, '2+ years' -> 24)."""
    m = _HORIZON.search(q or "")
    if not m:
        return None
    n = float(m.group(1))
    return n * {"month": 1, "year": 12, "week": 12 / 52}[m.group(2).lower()]


def _load_json(run_dir, fn, cache):
    if fn not in cache:
        try:
            with open(os.path.join(run_dir, fn), encoding="utf-8") as fh:
                cache[fn] = json.load(fh)
        except (OSError, ValueError):
            cache[fn] = None
    return cache[fn]


def eval_rule(rule, run_dir, inputs, cache):
    """-> (True | False | None, detail). None = unknown (file, field or input missing)."""
    if "input" in rule:
        val = inputs.get(rule["input"])
        if val is None:
            return None, f"input {rule['input']} not given"
        src = f"input {rule['input']}={val}"
    else:
        d = _load_json(run_dir, rule["file"], cache)
        val = None if d is None else _get(d, rule["path"])
        if val is None:
            return None, f"{rule['file']}:{rule['path']} missing"
        src = f"{rule['file']}:{rule['path']}={val}"
    try:
        return bool(_OPS[rule["op"]](val, rule["value"])), src
    except TypeError:
        return None, f"{src} not comparable with {rule['value']!r}"


def eval_lens(seat, run_dir, inputs, cache, request_type="single-equity"):
    """-> {seat, status on|off|unknown, reasons, missing}. Any-rule semantics: one true rule fires;
    else unknown when any rule is unknown; else off. Rules sharing a `group` are fallbacks for one
    fact (the first readable one decides); a rule with `types` applies only on those request types."""
    rules = [r for r in (config()["lens_rules"].get(seat) or {}).get("any", [])
             if not r.get("types") or request_type in r["types"]]
    on, unknown, off, missing, decided = [], [], [], set(), set()
    for r in rules:
        g = r.get("group")
        if g and g in decided:
            continue
        ok, detail = eval_rule(r, run_dir, inputs, cache)
        if ok is not None and g:
            decided.add(g)
        (on if ok else unknown if ok is None else off).append((g, f"{r.get('label', seat)} ({detail})"))
        if ok is None and "input" in r:
            missing.add(r["input"])
    unknown = [u for g, u in unknown if not g or g not in decided]
    on, off = [x for _, x in on], [x for _, x in off]
    missing = sorted(missing)
    if on:
        return {"seat": seat, "status": "on", "reasons": on}
    if not rules:
        return {"seat": seat, "status": "off", "reasons": ["no rule: force-include only"]}
    if missing or (unknown and not off):    # a CIO input decides it, or nothing could be read
        return {"seat": seat, "status": "unknown", "reasons": unknown + off, "missing": missing}
    out = {"seat": seat, "status": "off", "reasons": off}
    if unknown:     # a vendor field is missing but the readable rules are false
        out["data_gaps"] = unknown
    return out


def _manifest(run_dir):
    p = os.path.join(run_dir, "run_manifest.json")
    if not os.path.isfile(p):
        return {}
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


def seat_model(seat):
    """Model alias from the generated .claude/agents/<seat>.md frontmatter, else the persona source."""
    cands = [os.path.join(ROOT, ".claude", "agents", seat + ".md")]
    for sub in ("analysts", "investors", "traders", "internal", "round2"):
        cands.append(os.path.join(ROOT, "agents", sub, seat + ".md"))
    for p in cands:
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as fh:
                m = re.search(r"(?m)^model:\s*(\S+)", fh.read(4000))
            if m:
                return m.group(1)
    return None


def _pairs(items, what):
    out = {}
    for it in items or []:
        seat, _, reason = str(it).partition(":")
        seat = seat.strip()
        if seat not in config()["seats"]:
            raise ValueError(f"--{what} {seat!r}: not a seat in config/roster.json")
        if not reason.strip():
            raise ValueError(f"--{what} {seat}: give a reason (seat:reason)")
        out[seat] = reason.strip()
    return out


def plan(run_dir, inputs=None, force=None, exclude=None, request_type=None, profile=None):
    cfg = config()
    man = _manifest(run_dir)
    rtype = canonical_type(request_type or man.get("request_type"))
    prof = (profile or man.get("profile") or "standard").lower()
    if prof not in cfg["profiles"]:
        raise ValueError(f"unknown profile {prof!r}; one of {', '.join(cfg['profiles'])}")
    pcfg, tcfg = cfg["profiles"][prof], cfg["request_types"][rtype]
    inputs = {k: _coerce(v) for k, v in (inputs or {}).items()}
    sources = {k: "cli" for k in inputs}
    q = question(run_dir)
    if inputs.get("horizon_months") is None and horizon_months(q) is not None:
        inputs["horizon_months"], sources["horizon_months"] = horizon_months(q), "digest question"
    force, exclude = _pairs(force, "force"), _pairs(exclude, "exclude")

    core = list((pcfg.get("core") or {}).get(rtype) or tcfg["core"])
    specialist, inst_lenses, cand = None, [], list(tcfg.get("lenses", []))
    inst = inputs.get("instrument")
    if rtype == "single-equity" and prof != "quick":
        icfg = cfg["instruments"].get(inst) if isinstance(inst, str) else None
        if icfg:
            specialist = icfg["specialist"]
            inst_lenses = list(icfg.get("lenses_on", []))
            cand += [x for x in icfg.get("extra_lenses", []) if x not in cand]
        elif inputs.get("playbook") not in (None, False, "none"):
            specialist = "sector-specialist"
        if specialist:
            core.append(specialist)

    lenses, cache = [], {}
    for seat in inst_lenses:
        lenses.append({"seat": seat, "status": "on", "reasons": [cfg["instruments"][inst]["why"]]})
    for seat in cand:
        if seat in core or seat in inst_lenses:
            continue
        lenses.append(eval_lens(seat, run_dir, inputs, cache, rtype))
    budget = pcfg["max_lenses"]
    used = 0
    for lz in lenses:
        if lz["status"] == "on":
            if used < budget:
                used += 1
            else:
                lz["status"] = "over_budget"
    voting = core + [lz["seat"] for lz in lenses if lz["status"] == "on"]
    for seat, why in force.items():
        if seat in cfg["overlays"]:
            continue
        if seat not in voting:
            voting.append(seat)
        hit = next((lz for lz in lenses if lz["seat"] == seat), None)
        if hit:
            hit.update(status="forced", reasons=hit["reasons"] + [f"force-include: {why}"])
        else:
            lenses.append({"seat": seat, "status": "forced", "reasons": [f"force-include: {why}"]})
    for seat, why in exclude.items():
        voting = [s for s in voting if s != seat]
        core = [s for s in core if s != seat]
        hit = next((lz for lz in lenses if lz["seat"] == seat), None)
        if hit:
            hit.update(status="excluded", reasons=hit["reasons"] + [f"excluded: {why}"])
        else:
            lenses.append({"seat": seat, "status": "excluded", "reasons": [f"excluded: {why}"]})
    overlays = [s for s in cfg["overlays"] if s not in exclude]
    needs = sorted({m for lz in lenses if lz["status"] == "unknown" for m in lz.get("missing", [])})
    redteam = list(cfg["redteam"]["standard"]) if pcfg.get("redteam") == "full" else []
    seats = voting + overlays + redteam
    return {"run": os.path.basename(os.path.normpath(run_dir)), "request_type": rtype, "profile": prof,
            "question": q, "inputs": inputs, "input_sources": sources,
            "core": core, "voting": voting, "overlays": overlays,
            "round1_overlays": [s for s in tcfg.get("round1_overlays", []) if s in overlays],
            "redteam": redteam, "redteam_pending": "adversarial seat (and cro-postdraft) set by "
                                                  "`roster.py redteam <run> --draft <TOKEN>` in step 4",
            "specialist": specialist, "playbook": inputs.get("playbook") if specialist == "sector-specialist" else None,
            "lenses": lenses, "budget": {"max_lenses": budget, "used": used},
            "forced": force, "excluded": exclude, "needs_input": needs,
            "models": {s: seat_model(s) for s in seats}}


def _runtime_models(man, tiers):
    """Concrete host model ids for abstract seat tiers, from the run's platform+preset."""
    try:
        return models_cfg.resolve_seat_models(
            tiers, man.get("platform"), man.get("preset"), man.get("model"))
    except ValueError:
        return {}


def write(run_dir, p):
    """Store the plan in run_manifest.json `roster` (keys the lint and tally read, plus `plan`)."""
    path = os.path.join(run_dir, "run_manifest.json")
    man = _manifest(run_dir)
    old = man.get("roster") or {}
    tiers = {**(old.get("models") or {}), **p["models"]}
    man["roster"] = {**old, "core": p["core"], "voting": p["voting"], "overlays": p["overlays"],
                     "redteam": p["redteam"], "models": tiers,
                     "runtime_models": _runtime_models(man, tiers),
                     "plan": {"planned_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                              "request_type": p["request_type"], "profile": p["profile"], "inputs": p["inputs"],
                              "input_sources": p["input_sources"], "specialist": p["specialist"],
                              "playbook": p["playbook"], "round1_overlays": p["round1_overlays"],
                              "lenses": p["lenses"], "budget": p["budget"], "forced": p["forced"],
                              "excluded": p["excluded"], "needs_input": p["needs_input"]}}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(man, fh, indent=2)
        fh.write("\n")
    models_cfg.refresh(run_dir)
    return path


def redteam_for(draft, request_type="single-equity", profile="standard"):
    """Round-2 stems for a draft call token."""
    cfg = config()["redteam"]
    tok = (str(draft or "").strip().upper().split() or [""])[0]
    if not tok:
        raise ValueError("--draft needs the draft call token (BUY, ADD, HOLD, WAIT-FOR, PASS, AVOID, TRIM, EXIT ...)")
    rtype = canonical_type(request_type)
    stems = [cfg["adversarial"]["long" if tok in cfg["long_calls"] else "not_long"]]
    if config()["profiles"][profile].get("redteam") == "full":
        stems += cfg["standard"]
    if (rtype == "single-equity" and tok in ("BUY", "ADD")) or rtype == "portfolio-action":
        stems.append(cfg["cro_postdraft"])
    return stems


def set_redteam(run_dir, draft, write_it=True):
    man = _manifest(run_dir)
    r = man.get("roster") or {}
    plan_ = r.get("plan") or {}
    stems = redteam_for(draft, plan_.get("request_type") or man.get("request_type"),
                        (plan_.get("profile") or man.get("profile") or "standard").lower())
    if write_it:
        r["redteam"] = stems
        tiers = {**(r.get("models") or {}), **{s: seat_model(s) for s in stems}}
        r["models"] = tiers
        r["runtime_models"] = _runtime_models(man, tiers)
        r["draft_call"] = str(draft).strip()
        man["roster"] = r
        with open(os.path.join(run_dir, "run_manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(man, fh, indent=2)
            fh.write("\n")
        models_cfg.refresh(run_dir)
    return stems


def explain(request_type=None):
    cfg = config()
    types = [canonical_type(request_type)] if request_type else list(cfg["request_types"])
    out = {"profiles": {k: {"max_lenses": v["max_lenses"], "redteam": v.get("redteam")} for k, v in cfg["profiles"].items()},
           "overlays": cfg["overlays"], "request_types": {}}
    for t in types:
        tc = cfg["request_types"][t]
        out["request_types"][t] = {
            "core": tc["core"], "quick_core": (cfg["profiles"]["quick"].get("core") or {}).get(t, tc["core"]),
            "lenses": {s: [r.get("label") for r in (cfg["lens_rules"].get(s) or {}).get("any", [])] or ["force only"]
                       for s in tc.get("lenses", [])}}
    if not request_type or canonical_type(request_type) == "single-equity":
        out["instruments"] = cfg["instruments"]
    return out


def _kv(items):
    out = {}
    for it in items or []:
        k, sep, v = it.partition("=")
        if not sep:
            raise ValueError(f"--input {it!r}: use key=value")
        out[k.strip()] = v.strip()
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("run")
    p.add_argument("--input", action="append", default=[], help="key=value (see config/roster.json inputs)")
    p.add_argument("--force", action="append", default=[], help="seat:reason")
    p.add_argument("--exclude", action="append", default=[], help="seat:reason")
    p.add_argument("--type", dest="request_type")
    p.add_argument("--profile")
    p.add_argument("--write", action="store_true")
    p = sub.add_parser("redteam")
    p.add_argument("run")
    p.add_argument("--draft", required=True)
    p.add_argument("--write", action="store_true")
    p = sub.add_parser("explain")
    p.add_argument("--type", dest="request_type")
    a = ap.parse_args()
    if a.cmd == "plan":
        res = plan(a.run, _kv(a.input), a.force, a.exclude, a.request_type, a.profile)
        if a.write:
            res["written"] = write(a.run, res)
        jprint(res)
    elif a.cmd == "redteam":
        jprint({"redteam": set_redteam(a.run, a.draft, a.write), "written": a.write})
    else:
        jprint(explain(a.request_type))


if __name__ == "__main__":
    main_guard(main)
