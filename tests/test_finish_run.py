"""Tests for tools/decision_entry.py, scripts/finish_run.py and the contract rule that ties them together:
a run states its decision as data, the entry is generated, and nothing else is accepted. Offline.

  python tests/test_finish_run.py
"""
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in ("tools", "scripts"):
    sys.path.insert(0, os.path.join(ROOT, _p))
import contract_check as cc  # noqa: E402
import decision_entry as de  # noqa: E402
import decision_log as dl  # noqa: E402
import finish_run as fr  # noqa: E402

FAILS = 0
RUN = "2026-12-28-XMPL.DE"
SEATS = ("fundamental", "forensic-bear", "quality", "tail-risk", "quant-researcher", "passive-index")
os.environ["DEC_NOW"] = "2026-12-28T10:00:00"


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {str(detail)[:700]}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def example():
    with open(os.path.join(ROOT, "config", "decision.example.json"), encoding="utf-8") as fh:
        return json.load(fh)


def problems(data):
    try:
        de.all_fields(data)
        return []
    except de.DataError as e:
        return e.problems


def test_fields():
    kw = de.fields(example())
    check("the example file is valid", kw["triggers"][0] ==
          "XMPL.DE close <= 124 EUR -> BUY | after: 2027-01-04 | requires: halt-adds-lift", kw["triggers"])
    check("weekly kill, scenarios, fair value and forecasts take the entry grammar",
          (kw["kills"][0], kw["scenarios"], kw["fair_value"], kw["forecasts"][0]) ==
          ("XMPL.DE weekly-close < 92 EUR", "bull 171 (0.25) | base 128 (0.45) | bear 87 (0.3) EUR", "108 / 126 / 147 EUR",
           "F1 | P 0.55 | by 2027-12-15 | excess > 0"), kw)
    # each of these shapes was merged by hand in December 2026 and had to be waived
    d = example()
    d["triggers"] = ["KO close <= 60 USD AND SUGAR >= 20 USD/lb AND step < 2 -> look again"]
    d["kills"] = [{"ticker": "XMPL.DE", "close": "weekly", "op": "<", "level": "80 after the first buy", "ccy": "EUR"}]
    d["stance"] = "TRIM / keep a stub"
    d["forecasts"][0]["by"] = "in 12 months"
    del d["context"]
    p = problems(d)
    for field in ("triggers[0]", "kills[0].level", "stance", "forecasts[0].by", "context"):
        check(f"a malformed {field} is reported by name", any(x.startswith(field + ":") for x in p), p)
    d = example()
    d["context"] = "line one\n- Outcome: closed-right\n- Stance: BUY"
    check("a newline in a text field cannot add an entry line", "\n" not in de.fields(d)["prose"]["context"])
    d = example()
    d["call"], d["p_thessis"] = "<hard call>", 0.5
    p = problems(d)
    check("placeholders and unknown fields are refused", len(p) == 2, p)


def git(repo, *args):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                        "-c", "core.autocrlf=false", *args], cwd=repo, capture_output=True, encoding="utf-8")
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


def put(repo, rel, obj):
    path = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(obj if isinstance(obj, str) else json.dumps(obj, indent=2) + "\n")


def report(seat):
    round_ = 2 if seat.startswith("redteam") or seat.endswith("-r2") else 1
    v = {"schema": 2, "seat": seat, "round": round_, "stance": "NEUTRAL", "conviction": 5, "summary": "Fairly priced",
         "p_thesis": 0.5}
    return f"# {seat}\n\n## VERDICT\n\n```json\n{json.dumps(v)}\n```\n"


def new_run(repo, run=RUN, data=None):
    """What a host without a checkout can commit: reports, the memo and decision.json. No tool output."""
    data = data or example()
    r = data["run"]["roster"]
    for seat in [*r["voting"], *r["overlays"], *r["redteam"]]:
        put(repo, f"theses/{run}/reports/{seat}.md", report(seat))
    put(repo, f"theses/{run}/THESIS.md", "# XMPL.DE: simulated committee (single agent)\n\n## Decision card\n\nWAIT-FOR. Revenue was 512.3m EUR.\n\n"
        "## Outside view\n\n## Pre-mortem\n\n## What changed\n")
    put(repo, f"theses/{run}/sources/filing_facts.json", {"revenue_eur_m": 512.3})
    put(repo, f"theses/{run}/decision.json", data)


def finish(repo, run=RUN):
    rep = fr.run_all(repo, [run], "main")
    return (0 if rep["ok"] else 1), rep


def contract(repo):
    return cc.build_report(cc.run_checks(repo, "main", "HEAD"))


def data_rule(repo):
    """The decision-from-data rule alone, on the commit, as run_checks applies it."""
    with tempfile.TemporaryDirectory() as tmp:
        cc.export_head(repo, "HEAD", ["decisions", "theses"], tmp)
        return cc.check_decision_data(cc.changed_files(repo, "main", "HEAD"), lambda p: cc.git_text(repo, "HEAD", p), tmp,
                                      cc.make_runner(tmp))


def commit(repo, msg="c"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", msg)


@contextlib.contextmanager
def fresh_repo():
    with tempfile.TemporaryDirectory() as repo:
        git(repo, "init", "-q", "-b", "main")
        put(repo, "decisions/.gitkeep", "")
        put(repo, ".gitignore", "theses/**/ibkr_raw.json\n")
        commit(repo)
        git(repo, "checkout", "-q", "-b", "run")
        yield repo


def test_no_checkout_host():
    with fresh_repo() as repo:
        new_run(repo)
        commit(repo)
        fails = data_rule(repo)
        check("a run without its generated entry fails the contract", bool(fails), fails)
        check("--changed finds the run from the branch diff", fr.changed_runs(repo, "main") == [RUN])
        code, rep = finish(repo)
        check("finish builds everything a host without a checkout cannot", code == 0, rep)
        dec = rep["runs"][RUN]["dec_ids"][0]
        check("the id comes from the clock, and the manifest, models, tally and entry are written",
              dec == "DEC-20261228-100000" and set(rep["runs"][RUN]["written"]) == {
                  f"decisions/{dec}.md", *(f"theses/{RUN}/{n}" for n in ("run_manifest.json", "models.json", "verdicts.json"))}, rep)
        with open(os.path.join(repo, "decisions", dec + ".md"), encoding="utf-8") as fh:
            text = fh.read()
        n, errs = dl.check_dir(os.path.join(repo, "decisions"), exempt={})
        check("the entry passes decision_log check with no waiver", n == 1 and not errs, errs)
        check("run facts come from the run: mode, model, source, seats", all(x in text for x in (
            "- Run-mode: simulated\n", "- Model: muse-spark\n", "- Source: user-prompt\n", "- Seats: ", "fundamental=NEUTRAL:5")), text)
        check("nothing was committed or staged", git(repo, "log", "--oneline").count("\n") == 1
              and not git(repo, "diff", "--cached", "--name-only"))
        commit(repo)
        whole = contract(repo)
        check("CI's contract check passes on the committed run", whole["ok"], whole["failures"])
        code, rep = finish(repo)
        check("running it again changes nothing", code == 0 and rep["runs"][RUN]["written"] == [], rep)

        put(repo, f"decisions/{dec}.md", text.replace("P-thesis: 0.55", "P-thesis: 0.75"))
        commit(repo)
        fails = data_rule(repo)
        check("an entry edited by hand fails", len(fails) == 1 and "never edit the entry" in fails[0], fails)
        code, rep = finish(repo)
        check("finish restores it", code == 0 and rep["runs"][RUN]["written"] == [f"decisions/{dec}.md"], rep)
        put(repo, "decisions/DEC-20261228-110000.md", text.replace(dec, "DEC-20261228-110000"))
        commit(repo)
        fails = data_rule(repo)
        check("a second, typed thesis entry for the run fails", len(fails) == 1 and "not generated" in fails[0], fails)
        put(repo, "decisions/DEC-20261228-110000.md",
            text.replace(dec, "DEC-20261228-110000").replace(" (thesis)\n", " (theme)\n"))
        commit(repo)
        check("a theme entry beside the call is allowed", data_rule(repo) == [])
        os.remove(os.path.join(repo, "decisions", "DEC-20261228-110000.md"))
        commit(repo)

        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-edit", "run")
        git(repo, "checkout", "-q", "-b", "later")
        put(repo, f"decisions/{dec}.md", text.replace("- Outcome: open", "- Outcome: expired, no fill"))
        code, rep = finish(repo)
        check("closing a merged entry is left alone", code == 0 and rep["runs"][RUN]["written"] == [], rep)
        d = example()
        d["p_thesis"] = 0.9
        put(repo, f"theses/{RUN}/decision.json", d)
        code, rep = finish(repo)
        check("a merged forecast cannot be rewritten through its data",
              code == 1 and "already merged" in str(rep["runs"][RUN]), rep)


def test_clean_tree():
    """A figure backed only by an ignored file passes on the author's disk and fails in CI; here it must fail too."""
    with fresh_repo() as repo:
        new_run(repo)
        path = os.path.join(repo, "theses", RUN, "THESIS.md")
        with open(path, encoding="utf-8") as fh:
            memo = fh.read()
        put(repo, f"theses/{RUN}/THESIS.md", memo.replace("WAIT-FOR.", "WAIT-FOR. Cash is 7319.46 EUR."))
        put(repo, f"theses/{RUN}/ibkr_raw.json", {"cash": 7319.46})
        code, rep = finish(repo)
        check("an ignored file cannot source a number", code == 1 and "7319.46" in str(rep["contract"]["failures"]), rep)
        put(repo, f"theses/{RUN}/THESIS.md", memo.replace("WAIT-FOR.", "WAIT-FOR. The level is 132.5 EUR."))
        code, rep = finish(repo)
        check("decision.json cannot source its own numbers", code == 1 and "132.5" in str(rep["contract"]["failures"]), rep)
        put(repo, f"theses/{RUN}/sources/filing_facts.json", {"revenue_eur_m": 512.3, "spot": 132.5})
        code, rep = finish(repo)
        check("a tracked source can", code == 0, rep)


def test_command_line():
    with fresh_repo() as repo:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            none = fr.main(["--changed", "--base", "main", "--repo", repo])
            put(repo, f"theses/{RUN}/decision.json", {"schema": 1})
            bad = fr.main([f"theses/{RUN}", "--base", "main", "--repo", repo])
        check("exit 0 with nothing to finish, 1 with a problem", (none, bad) == (0, 1), out.getvalue())


def test_refusals():
    with fresh_repo() as repo:
        d = example()
        d["stance"] = "BUY-STAGED"
        d["run"]["mode"] = "simulated committee (single agent, all seats)"
        d["run"]["roster"]["voting"].append("astrologer")
        new_run(repo, data=copy.deepcopy(d))
        code, rep = finish(repo)
        errs = str(rep["runs"][RUN]["errors"])
        check("every problem comes back at once, and nothing is written", code == 1 and all(
            x in errs for x in ("stance:", "run.mode:", "astrologer")) and os.listdir(os.path.join(repo, "decisions")) == [".gitkeep"]
            and not os.path.exists(os.path.join(repo, "theses", RUN, "run_manifest.json")), rep)
        new_run(repo)
        put(repo, f"theses/{RUN}/run_manifest.json", {"mode": "simulated committee"})
        code, rep = finish(repo)
        check("a hand-written manifest is sent back, not overwritten", code == 1 and "delete it" in str(rep), rep)
        try:
            dl.cmd_new(type("A", (), {"dir": repo, "type": "thesis", "title": "x", "from_run": f"theses/{RUN}"})())
            refused = False
        except ValueError as e:
            refused = "finish_run.py" in str(e)
        check("decision_log new points a new run to the door", refused)


def test_hold_hurdle_fields():
    """Intent (HOLD hurdle): a HOLD in decision.json states the size it would buy today and a re-underwrite date."""
    d = example()
    d["stance"] = "HOLD"
    p = problems(d)
    check("a HOLD without the hurdle fields is refused by name",
          any(x.startswith("hold_size_pct:") for x in p) and any(x.startswith("re_underwrite:") for x in p), p)
    d.update(hold_size_pct=2.5, re_underwrite="2027-03-01")
    kw = de.fields(d)
    check("a HOLD with them carries both into the entry", (kw["hold_size_pct"], kw["re_underwrite"]) == (2.5, "2027-03-01"), kw)
    text = de.dl.render("DEC-20261228-100000", "2026-12-28", "t", "thesis", hold_size_pct=2.5, re_underwrite="2027-03-01")
    check("the entry prints them as machine lines", "- Hold-size: 2.5% NAV\n- Re-underwrite: 2027-03-01\n" in text, text)
    check("a non-HOLD needs neither", "hold_size_pct" not in de.fields(example()))


def test_several_names():
    with fresh_repo() as repo:
        a = example()
        run = a.pop("run")
        a.pop("_doc")
        a.pop("schema")
        b = copy.deepcopy(a)
        b.update(ticker="SU.PA", title="Second name 12-24m: AVOID", stance="AVOID", triggers=[], kills=[], p_fill=None)
        name = "2026-12-28-SCAN"
        new_run(repo, name, {"schema": 1, "decisions": [a, b], "run": run})
        code, rep = finish(repo, name)
        check("a run on several names gets one entry each", code == 0 and rep["runs"][name]["dec_ids"] ==
              ["DEC-20261228-100000", "DEC-20261228-100001"], rep)
        commit(repo)
        code, rep = finish(repo, name)
        check("their ids are kept", code == 0 and rep["runs"][name]["written"] == [], rep)
        check("the contract accepts both", data_rule(repo) == [])


def main():
    check("contract_check and decision_entry share the cut-off", cc.DATA_FROM == de.DATA_FROM)
    test_fields()
    test_hold_hurdle_fields()
    test_command_line()      # captures stdout, so not alongside the others
    with ThreadPoolExecutor(4) as pool:      # each works in its own repository, mostly waiting on subprocesses
        for f in [pool.submit(t) for t in (test_no_checkout_host, test_clean_tree, test_refusals, test_several_names)]:
            f.result()
    print("all ok" if not FAILS else f"{FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
