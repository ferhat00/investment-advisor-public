#!/usr/bin/env python3
"""Spawn prompts, rendered from the roster in run_manifest.json and config/spawn_templates/.

  python tools/spawn.py <run> --round 1            # voting seats + overlays + baseline (one batch)
  python tools/spawn.py <run> --round 2 --draft <TOKEN> [--source <seat>]
  python tools/spawn.py <run> --round 1 --seat fundamental --print

Writes <run>/spawn/<seat>.txt and <run>/spawn/index.json ({seat, subagent_type, model, round,
batch, prompt_file, report_path}). The CIO passes each prompt verbatim with subagent_type = the seat
(round 2: the stem) and writes nothing of its own into it.

A round-1 prompt holds the run folder, the neutral question (from SHARED_DIGEST.md), the digest
path, the name-level pack files the seat's persona names in its Tools section that exist in the run,
the sector-specialist playbook when there is one, and `REPORT_PATH: <path>`. Book-level files, the
house view, other seats' reports, manifests and the user's trade files are never listed (a pack
file can still hold a street target, e.g. analyst.json; the digest rule and the lint cover that), and every round-1 prompt is checked with verdicts.isolation_violations before it is
written; a hit is an error. Overlays get the house view and their own files; the baseline gets the
digest only. `--round 2` first sets roster.redteam from the draft call (tools/roster.py) and then
renders each pass with the house view, the draft and, for the bull pass, the round-1 seat it
borrows from (--source, required for redteam-bull).
"""
import argparse
import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402
import roster  # noqa: E402
import edge_triage  # noqa: E402
import models as models_cfg  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATES = os.path.join(ROOT, "config", "spawn_templates")
BOOK_FILES = ("portfolio_context.json", "size_book.json", "risk_cocrash.json", "systemic_tail.json",
              "cluster_stress.json", "opt.json", "scenario.json", "book_pca.json")
NEVER_ROUND1 = BOOK_FILES + ("prior_context.json", "decision.json", "baseline.json", "edge_triage.json", "run_manifest.json", "pack_manifest.json",
                             "verdicts.json", "portfolio_context_norm.json", "ibkr_raw.json", "trade_history.json")
NAME_LEVEL_MD = ("news_notes.md",)     # markdown pack files a seat may be pointed at
_FILE_TOKEN = re.compile(r"`?\b([A-Za-z0-9_*\-]+(?:\.[A-Za-z0-9_*\-]+)*\.(?:json|csv|md))\b`?")
BASELINE_TIER = "haiku"


def _rel(path):
    """Repo-relative path in forward-slash form (absolute when outside the repo), so the prompts
    run_trace.py reads and spawn/index.json are the same on Windows and POSIX."""
    p = os.path.abspath(path)
    rel = os.path.relpath(p, ROOT) if p.startswith(ROOT + os.sep) else p
    return rel.replace(os.sep, "/")


def persona_path(name):
    """Source persona for a seat, or for a round-2 stem (the persona whose `round2:` names it)."""
    for p in sorted(glob.glob(os.path.join(ROOT, "agents", "*", "*.md"))):
        if os.path.basename(p) == name + ".md":
            return p
    for p in sorted(glob.glob(os.path.join(ROOT, "agents", "*", "*.md"))):
        with open(p, encoding="utf-8") as fh:
            head = fh.read(3000)
        if re.search(r"(?m)^round2:\s*" + re.escape(name) + r"\s*$", head):
            return p
    return None


def tools_files(name):
    """Pack file names (and globs) the persona's Tools section names, in order."""
    p = persona_path(name)
    if not p:
        return []
    with open(p, encoding="utf-8") as fh:
        text = fh.read()
    m = re.search(r"(?ms)^#\s+Tools\s*$(.*?)(?=^#\s+\S)", text)
    seen = []
    for tok in _FILE_TOKEN.findall(m.group(1) if m else ""):
        if tok.endswith(".md") and tok not in NAME_LEVEL_MD:
            continue
        if tok not in seen:
            seen.append(tok)
    return seen


def pack_files(run_dir, name, round_):
    """Existing run-root files the persona names; round 1 drops book, manifest, trade and anchor files."""
    out = []
    for tok in tools_files(name):
        for path in sorted(glob.glob(os.path.join(run_dir, tok))):
            fn = os.path.basename(path)
            if round_ == 1 and (fn in NEVER_ROUND1 or fn.startswith("trade_stats")):
                continue
            if fn not in out:
                out.append(fn)
    return out


def _template(kind):
    with open(os.path.join(TEMPLATES, kind + ".md"), encoding="utf-8") as fh:
        return fh.read()


def _list(run_rel, files):
    return "\n".join(f"- {run_rel}/{f}" for f in files) if files else "- (none in this run)"


def _manifest(run_dir):
    with open(os.path.join(run_dir, "run_manifest.json"), encoding="utf-8") as fh:
        return json.load(fh)


def render_round1(run_dir, man, q):
    import verdicts
    r = man.get("roster") or {}
    plan = r.get("plan") or {}
    voting, overlays = list(r.get("voting") or []), list(r.get("overlays") or [])
    triage = edge_triage.read(run_dir)
    base_rate_line = (edge_triage.seat_base_rate_line(triage) + "\n") if triage else ""
    if not voting:
        raise ValueError("roster.voting is empty: run `python tools/roster.py plan <run> --write` first")
    run_rel = _rel(run_dir)
    book_subject = (plan.get("request_type") or man.get("request_type")) == "portfolio-action"
    every = voting + overlays + list(r.get("redteam") or [])
    r1_overlays = set(plan.get("round1_overlays") or [])
    items, errors = [], []
    for seat in voting:
        extra = ""
        if seat == "sector-specialist" and plan.get("playbook"):
            extra = f"Active playbook: {plan['playbook']}\n"
        extra += base_rate_line
        files = pack_files(run_dir, seat, 1)
        text = _template("round1").format(seat=seat, run=run_rel, question=q, digest=f"{run_rel}/SHARED_DIGEST.md",
                                          pack_files=_list(run_rel, files), extra=extra,
                                          report_path=f"{run_rel}/reports/{seat}.md")
        hits = verdicts.isolation_violations(seat, text, every, book_is_subject=book_subject)
        errors += [f"{seat}: prompt names {h['pattern']}" for h in hits]
        items.append({"seat": seat, "subagent_type": seat, "round": 1,
                      "batch": "round1",
                      "files": files, "text": text})
    for seat in overlays:
        when = ", with the round-1 voting seats (the book is the question)" if seat in r1_overlays else ""
        text = _template("overlay").format(seat=seat, when=when, run=run_rel, question=q,
                                           digest=f"{run_rel}/SHARED_DIGEST.md", house_view=f"{run_rel}/HOUSE_VIEW.md",
                                           pack_files=_list(run_rel, pack_files(run_dir, seat, 2)), extra="",
                                           report_path=f"{run_rel}/reports/{seat}.md")
        items.append({"seat": seat, "subagent_type": seat, "round": 1, "overlay": True, "batch": "round1", "text": text})
    text = _template("baseline").format(digest=f"{run_rel}/SHARED_DIGEST.md", question=q,
                                        baseline_path=f"{run_rel}/baseline.json")
    general = (models_cfg.platforms().get(man.get("platform")) or {}).get("general_agent", "general-purpose")
    items.append({"seat": "baseline", "subagent_type": general, "model": BASELINE_TIER, "round": 0,
                  "batch": "round1", "text": text})
    return items, errors


def _runtime_model(man, seat, tier_fallback):
    """Concrete model id for a spawn row: runtime_models > platform resolve > abstract tier."""
    roster_ = man.get("roster") or {}
    runtime = roster_.get("runtime_models") or {}
    if seat in runtime and runtime[seat]:
        return runtime[seat]
    choice = man.get("models_choice") or {}
    if seat == "baseline" and choice.get("baseline"):
        return choice["baseline"]
    tier = tier_fallback or (roster_.get("models") or {}).get(seat) or BASELINE_TIER
    try:
        return models_cfg.resolve_tier(tier, man.get("platform"), man.get("preset"), man.get("model"))
    except ValueError:
        return tier


def render_round2(run_dir, man, q, draft, source=None, write=True):
    stems = roster.set_redteam(run_dir, draft, write_it=write)
    r = (_manifest(run_dir) if write else man).get("roster") or {}
    run_rel = _rel(run_dir)
    if "redteam-bull" in stems:
        if not source:
            raise ValueError("redteam-bull needs --source <seat>: the strongest non-bear round-1 seat it borrows from")
        if source not in (r.get("voting") or []):
            raise ValueError(f"--source {source}: not a round-1 voting seat of this run")
    if not os.path.isfile(os.path.join(run_dir, "DRAFT_CONSENSUS.md")):
        raise ValueError("write DRAFT_CONSENSUS.md before rendering round 2")
    items = []
    for stem in stems:
        files = pack_files(run_dir, stem, 2)
        if stem in ("redteam-tail", "cro-postdraft"):
            files += [f for f in BOOK_FILES if os.path.isfile(os.path.join(run_dir, f)) and f not in files]
        extra = ""
        if stem == "redteam-bull":
            extra = (f"Strongest non-bear round-1 seat: `{source}`. Borrow its discipline and tools; "
                     f"its report: {run_rel}/reports/{source}.md\n")
        elif source and stem == "redteam-bear":
            extra = f"The other side's report: {run_rel}/reports/{source}.md\n"
        text = _template("round2").format(seat=stem, run=run_rel, question=q, digest=f"{run_rel}/SHARED_DIGEST.md",
                                          house_view=f"{run_rel}/HOUSE_VIEW.md",
                                          draft=f"{run_rel}/DRAFT_CONSENSUS.md", reports_dir=f"{run_rel}/reports/",
                                          extra=extra, pack_files=_list(run_rel, files),
                                          report_path=f"{run_rel}/reports/{stem}.md")
        items.append({"seat": stem, "subagent_type": stem, "round": 2, "batch": "round2", "files": files, "text": text})
    return items, []


def render(run_dir, round_, draft=None, source=None, write=True):
    man = _manifest(run_dir)
    q = roster.question(run_dir)
    if not q:
        raise ValueError("no 'Evaluate ...' question found in SHARED_DIGEST.md; write the digest first")
    if str(round_) == "1":
        items, errors = render_round1(run_dir, man, q)
    elif str(round_) == "2":
        items, errors = render_round2(run_dir, man, q, draft, source, write)
    else:
        raise ValueError("--round is 1 or 2")
    if errors:
        raise ValueError("round-1 isolation: " + "; ".join(errors))
    man = _manifest(run_dir)
    tiers = (man.get("roster") or {}).get("models") or {}
    index = []
    sdir = os.path.join(run_dir, "spawn")
    for it in items:
        rel_prompt = f"{_rel(sdir)}/{it['seat']}.txt"
        row = {k: v for k, v in it.items() if k != "text"}
        tier = tiers.get(it["seat"]) or roster.seat_model(it["seat"]) or it.get("model")
        row["tier"] = tier if it["seat"] != "baseline" else BASELINE_TIER
        row["model"] = _runtime_model(man, it["seat"], row["tier"])
        row.update(prompt_file=rel_prompt,
                   report_path=None if it["seat"] == "baseline" else f"{_rel(run_dir)}/reports/{it['seat']}.md")
        index.append(row)
        if write:
            os.makedirs(sdir, exist_ok=True)
            with open(os.path.join(sdir, it["seat"] + ".txt"), "w", encoding="utf-8") as fh:
                fh.write(it["text"])
    if write:
        ipath = os.path.join(sdir, "index.json")
        old = []
        if os.path.isfile(ipath):
            with open(ipath, encoding="utf-8") as fh:
                old = [x for x in json.load(fh) if x.get("batch", "").split("-")[0] != ("round2" if str(round_) == "2"
                                                                                       else "round1")
                       and not (str(round_) == "1" and x.get("batch") == "step2-quarantine")]
        with open(ipath, "w", encoding="utf-8") as fh:
            json.dump(old + index, fh, indent=2)
            fh.write("\n")
    return {"run": _rel(run_dir), "round": round_, "prompts": index,
            "texts": {it["seat"]: it["text"] for it in items}}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("--round", required=True, choices=("1", "2"))
    ap.add_argument("--draft", help="round 2: the draft call token (BUY, HOLD, PASS, ...)")
    ap.add_argument("--source", help="round 2: the round-1 seat the bull pass borrows from (required for redteam-bull)")
    ap.add_argument("--seat", help="print only this seat's prompt")
    ap.add_argument("--print", action="store_true", help="print prompt texts instead of the index")
    ap.add_argument("--dry-run", action="store_true", help="render and check, write nothing")
    a = ap.parse_args()
    if a.round == "2" and not a.draft:
        raise ValueError("--round 2 needs --draft <TOKEN>")
    res = render(a.run, a.round, a.draft, a.source, write=not a.dry_run)
    if a.print or a.seat:
        for seat, text in res["texts"].items():
            if not a.seat or seat == a.seat:
                print(f"===== {seat}\n{text}")
    else:
        res.pop("texts")
        jprint(res)


if __name__ == "__main__":
    main_guard(main)
