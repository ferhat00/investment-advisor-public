"""Offline tests for the decision feedback loop: v2 machine lines, decision_log new/check,
decision_review sweep/close, and decision_scoring horizon / benchmark / seat scoring.

No network: price series are injected (closes_fn) or common.yf_history is monkeypatched.
Run: python tests/test_decisions.py
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TOOLS = os.path.join(ROOT, "tools")
sys.path.insert(0, TOOLS)

import decision_log as dl  # noqa: E402
import decision_review as dr  # noqa: E402
import decision_scoring as ds  # noqa: E402
import prompt_version as pv  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def entry_text(dec_id, date, typ="thesis", ticker="ENR.DE", ref="130.14 EUR", stance="WAIT-FOR 0% now",
               review_by="2027-02-12", v2=(), outcome="open", eol="\n"):
    lines = [f"### {dec_id} — {date} — Test entry ({typ})",
             f"- Ticker(s): {ticker}", f"- Ref-price: {ref}", f"- Stance: {stance}",
             f"- Review-by: {review_by}", *v2,
             "- Decision:", "  - **Call:** x", "- Rationale:", "  - y", "- Context: z",
             "- Agents/Tools: n/a", "- Kill / invalidation: free text",
             f"- Outcome: {outcome}", "- Link: theses/x/THESIS.md", ""]
    return eol.join(lines)


def write(ddir, dec_id, text):
    os.makedirs(ddir, exist_ok=True)
    with open(os.path.join(ddir, dec_id + ".md"), "w", encoding="utf-8", newline="") as f:
        f.write(text)


def series(start, end, fn):
    idx = pd.bdate_range(start, end)
    return pd.Series([fn(i, d) for i, d in enumerate(idx)], index=idx, dtype=float)


# --------------------------------------------------------------------------- parsing
def test_parse_v2():
    p = ds.parse_machine_v2([
        "- Horizon-days: 365", "- Benchmark: SPY",
        "- Trigger: ENR.DE close <= 122 EUR -> BUY", "- Trigger: event: Q1 print >= 5 GW",
        "- Kill: ENR.DE weekly-close < 95 EUR", "- Run-mode: committee",
        "- Seats: fundamental=LONG:6, forensic-bear=AVOID:6, tail-risk=NEUTRAL:4.5"])
    check("v2 parse clean", p["errors"] == [] and p["present"], str(p["errors"]))
    check("v2 scalars", p["horizon_days"] == 365 and p["benchmark"] == "SPY" and p["run_mode"] == "committee")
    t = p["triggers"][0]
    check("v2 trigger fields", (t["ticker"], t["series"], t["op"], t["level"], t["ccy"], t["token"])
          == ("ENR.DE", "close", "<=", 122.0, "EUR", "BUY"))
    check("v2 event trigger", p["triggers"][1]["kind"] == "event" and "Q1 print" in p["triggers"][1]["text"])
    check("v2 kill weekly", p["kills"][0]["series"] == "weekly-close" and p["kills"][0]["token"] is None)
    check("v2 seats", p["seats"] == {"fundamental": ("LONG", 6.0), "forensic-bear": ("AVOID", 6.0),
                                      "tail-risk": ("NEUTRAL", 4.5)})
    check("v2 'Kill / invalidation' is not a Kill line", ds.parse_machine_v2(
        ["- Kill / invalidation: guide cut"])["present"] is False)
    check("v2 absent -> present False", ds.parse_machine_v2("### x\n- Stance: BUY\n")["present"] is False)

    def errs(*lines):
        return ds.parse_machine_v2(list(lines))["errors"]
    check("v2 bad op", bool(errs("- Trigger: A close => 5 USD")))
    check("v2 bad series", bool(errs("- Trigger: A daily < 5 USD")))
    check("v2 bad token", any("token" in e for e in errs("- Trigger: A close < 5 USD -> MAYBE")))
    check("v2 kill with token", any("no '->" in e for e in errs("- Kill: A close < 5 USD -> BUY")))
    check("v2 missing ccy", bool(errs("- Kill: A close < 5")))
    check("v2 bad horizon", bool(errs("- Horizon-days: 0")) and bool(errs("- Horizon-days: 4000"))
          and bool(errs("- Horizon-days: abc")))
    check("v2 bad run-mode", bool(errs("- Run-mode: sim")))
    check("v2 bad seat stance", bool(errs("- Seats: a=BUY:5")))
    check("v2 bad seat shape", bool(errs("- Seats: a LONG 5")))
    check("v2 duplicate horizon", any("duplicate" in e for e in errs("- Horizon-days: 5", "- Horizon-days: 6")))
    check("v2 placeholder is an error", bool(errs("- Horizon-days: <days 1-3650>")))
    check("outcome tokens", all(ds.outcome_valid(x) for x in (
        "open", "open (rolled)", "killed: stop fired", "closed-right 2026", "expired", "triggered",
        "superseded:DEC-20261113-100000 re-underwrite")))
    check("outcome tokens bad", not any(ds.outcome_valid(x) for x in (
        "", "superseded by DEC-20261113-100000", "superseded:DEC", "opened", "closed", "reviewed 2026-10-22")))


# --------------------------------------------------------------------------- new / check
VERDICTS = {"status": "ok", "mode": "committee", "no_edge": [], "rows": [
    {"seat": "fundamental", "round": 1, "stance": "LONG", "conviction": 6},
    {"seat": "forensic-bear", "round": 1, "stance": "AVOID", "conviction": 6},
    {"seat": "cro", "round": 1, "stance": "NEUTRAL", "conviction": 7},
    {"seat": "fundamental", "round": 2, "stance": "LONG", "conviction": 3},
    {"seat": "redteam-bear", "round": 2, "stance": "AVOID", "conviction": 8},
    {"seat": "redteam-x", "round": 1, "stance": "AVOID", "conviction": 8}]}


def _report(seat, stance, conv):
    obj = {"schema": 1, "seat": seat, "round": 1, "stance": stance, "conviction": conv, "summary": "s"}
    return "# r\n\n## VERDICT — x\n\n```json\n" + json.dumps(obj) + "\n```\n"


def run_new(ddir, now, *extra):
    env = dict(os.environ, DEC_NOW=now, PYTHONUTF8="1")
    return subprocess.run([sys.executable, "decision_log.py", "new", "--dir", ddir, "--type", "thesis",
                           "--title", "T", "--ticker", "ENR.DE", "--ref-price", "130.14 EUR",
                           "--stance", "WAIT-FOR 0%", "--review-by", "2027-02-12", *extra],
                          cwd=TOOLS, capture_output=True, text=True, env=env)


def test_new_and_from_run():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        run = os.path.join(tmp, "run")
        os.makedirs(run)
        with open(os.path.join(run, "verdicts.json"), "w", encoding="utf-8") as fh:
            json.dump(VERDICTS, fh)
        with open(os.path.join(run, "run_manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"schema": 1, "mode": "committee", "roster": {}}, fh)
        with open(os.path.join(run, "baseline.json"), "w", encoding="utf-8") as fh:
            json.dump({"p_thesis": 0.5}, fh)
        r = run_new(ddir, "2026-11-13T10:00:00", "--horizon-days", "365", "--benchmark", "SPY", "--p-fill", "0.4",
                    "--trigger", "ENR.DE close <= 122 EUR -> BUY", "--trigger", "event: Q1 print",
                    "--kill", "ENR.DE weekly-close < 95 EUR", "--from-run", run,
                    "--p-thesis", "0.55", "--scenarios", "bull 170 (0.25) | base 130 (0.45) | bear 90 (0.30) EUR",
                    "--fair-value", "110 / 128 / 150 EUR", "--user-prior", "asked: should I buy now?")
        check("new all flags exit 0", r.returncode == 0, r.stdout[-200:] + r.stderr[-200:])
        path = os.path.join(ddir, "DEC-20261113-100000.md")
        txt = open(path, encoding="utf-8").read() if os.path.isfile(path) else ""
        lines = txt.splitlines()
        i = lines.index("- Review-by: 2027-02-12")
        check("new v2 lines after Review-by, before Decision", lines[i + 1:i + 19] == [
            "- Horizon-days: 365", "- Benchmark: SPY", "- P-thesis: 0.55", "- P-fill: 0.4", "- P-baseline: 0.5",
            "- Scenarios: bull 170 (0.25) | base 130 (0.45) | bear 90 (0.30) EUR",
            "- Fair-value: 110 / 128 / 150 EUR", "- User-prior: asked: should I buy now?",
            "- Trigger: ENR.DE close <= 122 EUR -> BUY",
            "- Trigger: event: Q1 print", "- Kill: ENR.DE weekly-close < 95 EUR", "- Run-mode: committee",
            "- Model: <model id, e.g. claude-opus-5-5; none if Run-mode none>",
            "- Prompt-SHA: <12-hex prompt hash from run_manifest.json; none if Run-mode none>",
            "- Edge: <informational | analytical | behavioural | structural | none>",
            "- Source: <user-prompt | screen | watch-trigger | holding-review>",
            "- Forecast: F1 | P <0-1> | by <YYYY-MM-DD, within 365d> | <excess > 0 | KPI at the next print>",
            "- Seats: fundamental=LONG:6, forensic-bear=AVOID:6, cro=NEUTRAL:7"] and lines[i + 19] == "- Decision:",
            str(lines[i + 1:i + 20]))
        n, errs = dl.check_dir(ddir, None)
        check("new entry (post-cutoff, WAIT-FOR+Trigger) passes check", n == 1 and not [e for e in errs
              if "placeholder" not in e and "Call" not in e
              and "Model must" not in e and "Prompt-SHA must" not in e
              and "Edge must" not in e and "Source must" not in e and "Forecast P must" not in e], str(errs))

        # --p-baseline wins over baseline.json; no baseline.json -> no line, never an error
        r = run_new(ddir, "2026-11-13T10:30:00", "--from-run", run, "--p-baseline", "0.7")
        t5 = open(os.path.join(ddir, "DEC-20261113-103000.md"), encoding="utf-8").read()
        check("--p-baseline overrides baseline.json", "- P-baseline: 0.7" in t5 and "- P-baseline: 0.5" not in t5)
        r = run_new(ddir, "2026-11-13T10:31:00", "--from-run", run)
        t5b = open(os.path.join(ddir, "DEC-20261113-103100.md"), encoding="utf-8").read()
        check("--from-run prefills P-baseline from baseline.json", "- P-baseline: 0.5" in t5b)
        run3 = os.path.join(tmp, "run3")
        os.makedirs(run3)
        for fn_, body in (("run_manifest.json", {"schema": 1, "mode": "simulated", "roster": {}}),):
            with open(os.path.join(run3, fn_), "w", encoding="utf-8") as fh:
                json.dump(body, fh)
        r = run_new(ddir, "2026-11-13T10:32:00", "--from-run", run3)
        t5c = open(os.path.join(ddir, "DEC-20261113-103200.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("--from-run without baseline.json: no P-baseline line, no error", r.returncode == 0 and "P-baseline" not in t5c)
        before0 = sorted(os.listdir(ddir))
        r = run_new(ddir, "2026-11-13T10:33:00", "--p-fill", "1.2")
        check("bad --p-fill refused", r.returncode != 0 and sorted(os.listdir(ddir)) == before0)
        r = run_new(ddir, "2026-11-13T10:34:00", "--p-baseline", "-0.1")
        check("bad --p-baseline refused", r.returncode != 0 and sorted(os.listdir(ddir)) == before0)

        # simulated run: no verdicts.json -> tally_run from reports; explicit --run-mode wins
        run2 = os.path.join(tmp, "run2")
        os.makedirs(os.path.join(run2, "reports"))
        with open(os.path.join(run2, "run_manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"schema": 1, "mode": "simulated", "roster": {}}, fh)
        with open(os.path.join(run2, "reports", "fundamental.md"), "w", encoding="utf-8") as fh:
            fh.write(_report("fundamental", "LONG", 7))
        r = run_new(ddir, "2026-11-13T10:00:00", "--from-run", run2)
        check("new --from-run simulated", r.returncode == 0)
        t2 = open(os.path.join(ddir, "DEC-20261113-100001.md"), encoding="utf-8").read()
        check("simulated run-mode + seats from tally", "- Run-mode: simulated" in t2
              and "- Seats: fundamental=LONG:7" in t2, t2[:400])
        check("market skeleton keeps Horizon placeholder", "- Horizon-days: <days 1-3650>" in t2)
        r = run_new(ddir, "2026-11-13T10:00:00", "--from-run", run2, "--run-mode", "none")
        t3 = open(os.path.join(ddir, "DEC-20261113-100002.md"), encoding="utf-8").read()
        check("--run-mode overrides --from-run", "- Run-mode: none" in t3)

        # no Trigger/Kill lines unless provided
        r = run_new(ddir, "2026-11-13T11:00:00")
        t4 = open(os.path.join(ddir, "DEC-20261113-110000.md"), encoding="utf-8").read()
        check("no Trigger/Kill lines unless provided", "- Trigger:" not in t4 and "- Kill:" not in t4
              and "- Run-mode: <" in t4)
        # bad flags / legacy run fail without claiming an id
        before = sorted(os.listdir(ddir))
        r = run_new(ddir, "2026-11-13T12:00:00", "--trigger", "ENR.DE close ~ 122 EUR")
        check("bad --trigger refused", r.returncode != 0 and sorted(os.listdir(ddir)) == before, r.stdout[:120])
        r = run_new(ddir, "2026-11-13T12:00:00", "--from-run", os.path.join(tmp, "nope"))
        check("--from-run legacy/absent refused", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
        r = run_new(ddir, "2026-11-13T12:00:00", "--horizon-days", "0")
        check("bad --horizon-days refused", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
        r = run_new(ddir, "2026-11-13T12:00:00", "--p-thesis", "1.4")
        check("bad --p-thesis refused", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
        r = run_new(ddir, "2026-11-13T12:00:00", "--scenarios", "bull 170 (0.5) | bear 90 (0.3) EUR")
        check("--scenarios not summing to 1 refused", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _fake_root(tmp, agents=None, orch="# orch\n"):
    """Temp prompt root: ORCHESTRATOR.md + agents/*.md (None -> omit the dir)."""
    root = os.path.join(tmp, "proot")
    os.makedirs(root, exist_ok=True)
    if orch is not None:
        with open(os.path.join(root, "ORCHESTRATOR.md"), "wb") as fh:
            fh.write(orch.encode("utf-8"))
    if agents is not None:
        os.makedirs(os.path.join(root, "agents", "sub"), exist_ok=True)
        for name, body in agents.items():
            with open(os.path.join(root, "agents", name), "wb") as fh:
                fh.write(body.encode("utf-8"))
    return root


def test_attributable():
    tmp = tempfile.mkdtemp()
    os.environ.pop("COMMITTEE_MODEL", None)
    try:
        # prompt_sha: deterministic, CRLF-insensitive, content-sensitive, ValueError on missing pieces
        a = {"a.md": "alpha\nline2\n", "sub/b.md": "beta\n"}
        r1 = _fake_root(os.path.join(tmp, "1"), a)
        r2 = _fake_root(os.path.join(tmp, "2"), {k: v.replace("\n", "\r\n") for k, v in a.items()},
                        orch="# orch\r\n")
        r3 = _fake_root(os.path.join(tmp, "3"), dict(a, **{"a.md": "alpha CHANGED\nline2\n"}))
        h1 = pv.prompt_sha(r1)
        check("prompt_sha: 12 lowercase hex", len(h1) == 12 and all(c in "0123456789abcdef" for c in h1), h1)
        check("prompt_sha: deterministic", h1 == pv.prompt_sha(r1))
        check("prompt_sha: CRLF-insensitive", h1 == pv.prompt_sha(r2))
        check("prompt_sha: changes when an agents file changes", h1 != pv.prompt_sha(r3))
        for label, root in (("no agents/", _fake_root(os.path.join(tmp, "4"), None)),
                            ("no ORCHESTRATOR.md", _fake_root(os.path.join(tmp, "5"), a, orch=None))):
            try:
                pv.prompt_sha(root)
                ok = False
            except ValueError:
                ok = True
            check(f"prompt_sha: ValueError on {label}", ok)

        # grammar
        p = ds.parse_machine_v2(["- Model: claude-opus-5-5", "- Prompt-SHA: 73f44aea3d33"])
        check("parse Model + Prompt-SHA", p["model"] == "claude-opus-5-5" and p["prompt_sha"] == "73f44aea3d33"
              and not p["errors"], str(p))
        p = ds.parse_machine_v2(["- Model: none", "- Prompt-SHA: none"])
        check("parse none/none", p["model"] == "none" and p["prompt_sha"] == "none" and not p["errors"])
        p = ds.parse_machine_v2(["- Model: us.anthropic.claude-opus-5-5[1m]"])
        check("parse Model with dots/brackets", p["model"] == "us.anthropic.claude-opus-5-5[1m]" and not p["errors"])
        check("absent -> None", ds.parse_machine_v2(["- Horizon-days: 5"])["model"] is None
              and ds.parse_machine_v2(["- Horizon-days: 5"])["prompt_sha"] is None)
        for line, key in (("- Model: has space", "Model"), ("- Model: <model id>", "Model"),
                          ("- Prompt-SHA: ABCDEF1234", "Prompt-SHA"), ("- Prompt-SHA: abc12", "Prompt-SHA"),
                          ("- Prompt-SHA: xyz1234567", "Prompt-SHA"), ("- Prompt-SHA: " + "a" * 65, "Prompt-SHA")):
            p = ds.parse_machine_v2([line])
            check(f"bad {line[:34]!r} -> error", any(key in e for e in p["errors"]), str(p["errors"]))
        check("duplicate Model line -> error",
              any("duplicate Model" in e for e in ds.parse_machine_v2(["- Model: a", "- Model: b"])["errors"]))
        # G-14a: Edge / Source grammar
        p = ds.parse_machine_v2(["- Edge: analytical", "- Source: screen"])
        check("parse Edge + Source", p["edge"] == "analytical" and p["source"] == "screen" and not p["errors"], str(p))
        for ed in ds.EDGE_TYPES:
            check(f"Edge {ed} parses", ds.parse_machine_v2([f"- Edge: {ed}"])["edge"] == ed)
        for so in ds.SOURCES:
            check(f"Source {so} parses", ds.parse_machine_v2([f"- Source: {so}"])["source"] == so)
        p = ds.parse_machine_v2(["- Edge: Behavioral", "- Source: User-Prompt"])
        check("Edge behavioral alias + case folded", p["edge"] == "behavioural" and p["source"] == "user-prompt"
              and not p["errors"], str(p))
        check("Edge/Source absent -> None", ds.parse_machine_v2(["- Horizon-days: 5"])["edge"] is None
              and ds.parse_machine_v2(["- Horizon-days: 5"])["source"] is None)
        for line, key in (("- Edge: luck", "Edge"), ("- Edge: analytical | structural", "Edge"),
                          ("- Edge: <informational | analytical>", "Edge"), ("- Edge:", "Edge"),
                          ("- Source: telepathy", "Source"), ("- Source: screen, watch-trigger", "Source"),
                          ("- Source: none", "Source")):
            p = ds.parse_machine_v2([line])
            check(f"bad {line[:34]!r} -> error", any(e.startswith(key) for e in p["errors"]) and p[key.lower()] is None,
                  str(p["errors"]))
        check("duplicate Edge line -> error",
              any("duplicate Edge" in e for e in ds.parse_machine_v2(["- Edge: none", "- Edge: none"])["errors"]))
        e = ds._parse_lines(entry_text("DEC-20261119-100000", "2026-11-19",
                                       v2=["- Edge: structural", "- Source: holding-review"]).splitlines())[0]
        ds.score_entry(e, [])
        check("score_entry carries edge/source", e.get("edge") == "structural" and e.get("source") == "holding-review")
        e = ds._parse_lines(entry_text("DEC-20261119-100000", "2026-11-19",
                                       v2=["- Model: m-1", "- Prompt-SHA: abcdef1"]).splitlines())[0]
        ds.score_entry(e, [])
        check("score_entry carries model/prompt_sha", e.get("model") == "m-1" and e.get("prompt_sha") == "abcdef1")

        # check(): cut-off behaviour
        def verdict(dec_id, date, **kw):
            d = os.path.join(tmp, "c" + dec_id)
            write(d, dec_id, entry_text(dec_id, date, **kw))
            return dl.check_dir(d, None)

        base = ["- Horizon-days: 180", "- Trigger: ENR.DE close <= 122 EUR -> BUY",
                "- Kill: ENR.DE weekly-close < 95 EUR", "- P-thesis: 0.5", "- P-fill: 0.4"]
        pre, post = "DEC-20261117-100000", "DEC-20261119-100000"
        FC1 = "- Forecast: F1 | P 0.6 | by 2027-02-12 | Q4 data-centre revenue >= 40bn USD at the print"
        check("cut-off id", dl.MACHINE_V4_FROM == "DEC-20261118-000000")
        n, e = verdict(pre, "2026-11-17", v2=base + ["- Run-mode: committee"])
        check("pre-cutoff entry without Model/Prompt-SHA passes", not e, str(e))
        n, e = verdict(pre, "2026-11-17", v2=base + ["- Run-mode: committee", "- Model: bad model"])
        check("pre-cutoff bad Model still fails", any("Model" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + ["- Run-mode: committee"])
        check("post-cutoff thesis without Model/Prompt-SHA fails",
              any("Model required" in x for x in e) and any("Prompt-SHA required" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + ["- Run-mode: committee", "- Model: claude-opus-5-5",
                                                      "- Prompt-SHA: 73f44aea3d33"])
        check("post-cutoff thesis without Edge/Source fails (Model/Prompt-SHA present)",
              any("Edge" in x and "required" in x for x in e) and any("Source" in x and "required" in x for x in e)
              and not any("Model" in x or "Prompt-SHA" in x for x in e), str(e))
        n, e = verdict(pre, "2026-11-17", v2=base + ["- Run-mode: committee", "- Edge: luck"])
        check("pre-cutoff bad Edge still fails", any("Edge" in x for x in e), str(e))
        n, e = verdict(pre, "2026-11-17", v2=base + ["- Run-mode: committee", "- Edge: none", "- Source: screen"])
        check("pre-cutoff entry may carry Edge/Source", not e, str(e))
        ok_v2 = base + ["- Run-mode: committee", "- Model: claude-opus-5-5", "- Prompt-SHA: 73f44aea3d33",
                        "- Edge: analytical", "- Source: user-prompt", FC1]
        n, e = verdict(post, "2026-11-19", v2=ok_v2)
        check("post-cutoff thesis with all four passes", not e, str(e))
        n, e = verdict(post, "2026-11-19", v2=ok_v2[:-3] + ["- Edge: none", "- Source: watch-trigger", FC1])
        check("Edge none is a valid claim post-cutoff", not e, str(e))
        n, e = verdict(post, "2026-11-19", v2=ok_v2[:-3] + ["- Edge: <informational | analytical>", "- Source: screen", FC1])
        check("post-cutoff placeholder Edge fails once (grammar)", sum("Edge" in x for x in e) == 1, str(e))
        n, e = verdict(post, "2026-11-19", v2=ok_v2[:-3] + ["- Edge: analytical", "- Source: nope", FC1])
        check("post-cutoff bad Source fails once (grammar)", sum("Source" in x for x in e) == 1, str(e))
        n, e = verdict(post, "2026-11-19", v2=base + ["- Run-mode: none", "- Model: none", "- Prompt-SHA: none"])
        check("Run-mode none does not waive Edge/Source", any("Edge" in x for x in e) and any("Source" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + ["- Run-mode: committee", "- Model: none",
                                                      "- Prompt-SHA: 73f44aea3d33"])
        check("Model none with Run-mode committee fails", any("Model none" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + ["- Run-mode: simulated", "- Model: claude-opus-5-5",
                                                      "- Prompt-SHA: none"])
        check("Prompt-SHA none with Run-mode simulated fails", any("Prompt-SHA none" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + ["- Run-mode: none", "- Model: none", "- Prompt-SHA: none",
                                                      "- Edge: none", "- Source: user-prompt", FC1])
        check("none/none passes with Run-mode none", not e, str(e))
        n, e = verdict(post, "2026-11-19", v2=base + ["- Run-mode: committee", "- Model: <model id>",
                                                      "- Prompt-SHA: 73f44aea3d33"])
        check("post-cutoff placeholder Model fails once (grammar)", sum("Model" in x for x in e) == 1, str(e))
        n, e = verdict(post, "2026-11-19", typ="theme", ticker="BOOK", ref="NAV 1", stance="WATCH")
        check("post-cutoff theme entry not required to carry them", not any("Model" in x for x in e), str(e))

        # new --from-run / new
        ddir = os.path.join(tmp, "decisions")
        runA = os.path.join(tmp, "runA")
        runB = os.path.join(tmp, "runB")
        for rd, man in ((runA, {"schema": 2, "mode": "committee", "roster": {}, "model": "claude-opus-5-5",
                                "prompt_sha": "73f44aea3d33"}),
                        (runB, {"schema": 2, "mode": "committee", "roster": {}})):
            os.makedirs(rd)
            with open(os.path.join(rd, "verdicts.json"), "w", encoding="utf-8") as fh:
                json.dump(VERDICTS, fh)
            with open(os.path.join(rd, "run_manifest.json"), "w", encoding="utf-8") as fh:
                json.dump(man, fh)
        r = run_new(ddir, "2026-11-19T10:00:00", "--from-run", runA)
        t = open(os.path.join(ddir, "DEC-20261119-100000.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("new --from-run fills Model + Prompt-SHA after Run-mode",
              "- Run-mode: committee\n- Model: claude-opus-5-5\n- Prompt-SHA: 73f44aea3d33\n" in t and "gaps" not in r.stdout,
              r.stdout[-300:] + r.stderr[-200:])
        r = run_new(ddir, "2026-11-19T10:01:00", "--from-run", runB)
        t = open(os.path.join(ddir, "DEC-20261119-100100.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        gaps = json.loads(r.stdout).get("gaps", []) if r.returncode == 0 else []
        check("new --from-run, manifest without prompt_sha: placeholder + gap, no back-fill",
              "- Prompt-SHA: <12-hex" in t and pv.prompt_sha() not in t and any("Prompt-SHA" in g for g in gaps),
              str(gaps))
        r = run_new(ddir, "2026-11-19T10:02:00", "--from-run", runB, "--model", "claude-fable-5-2",
                    "--prompt-sha", "abcdef123456")
        t = open(os.path.join(ddir, "DEC-20261119-100200.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("explicit flags beat the manifest", "- Model: claude-fable-5-2" in t and "- Prompt-SHA: abcdef123456" in t
              and "gaps" not in r.stdout)
        env = dict(os.environ, DEC_NOW="2026-11-19T10:03:00", PYTHONUTF8="1", COMMITTEE_MODEL="claude-opus-5-5")
        r = subprocess.run([sys.executable, "decision_log.py", "new", "--dir", ddir, "--type", "thesis",
                            "--title", "T"], cwd=TOOLS, capture_output=True, text=True, env=env)
        t = open(os.path.join(ddir, "DEC-20261119-100300.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("new without --from-run: COMMITTEE_MODEL + the current prompt hash",
              "- Model: claude-opus-5-5" in t and f"- Prompt-SHA: {pv.prompt_sha()}" in t, r.stdout[-200:] + r.stderr[-200:])
        r = run_new(ddir, "2026-11-19T10:04:00")
        t = open(os.path.join(ddir, "DEC-20261119-100400.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("new without a model leaves the Model placeholder",
              "- Model: <model id" in t)
        # G-14a: --edge / --source, manifest source, bad flags refused before an id is claimed
        runC = os.path.join(tmp, "runC")
        os.makedirs(runC)
        with open(os.path.join(runC, "verdicts.json"), "w", encoding="utf-8") as fh:
            json.dump(VERDICTS, fh)
        with open(os.path.join(runC, "run_manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"schema": 2, "mode": "committee", "roster": {}, "source": "screen"}, fh)
        r = run_new(ddir, "2026-11-19T10:04:30", "--edge", "behavioral", "--source", "watch-trigger")
        t = open(os.path.join(ddir, "DEC-20261119-100430.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("new --edge/--source writes both (behavioral -> behavioural)",
              "- Prompt-SHA:" in t and "\n- Edge: behavioural\n- Source: watch-trigger\n" in t,
              r.stdout[-200:] + r.stderr[-200:])
        r = run_new(ddir, "2026-11-19T10:04:40", "--from-run", runC)
        t = open(os.path.join(ddir, "DEC-20261119-100440.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("new --from-run picks up the manifest source; Edge stays a placeholder",
              "- Source: screen\n" in t and "- Edge: <informational" in t and "Source:" not in r.stdout,
              r.stdout[-200:] + r.stderr[-200:])
        r = run_new(ddir, "2026-11-19T10:04:50", "--from-run", runC, "--source", "holding-review")
        t = open(os.path.join(ddir, "DEC-20261119-100450.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("explicit --source beats the manifest", "- Source: holding-review\n" in t)
        r = run_new(ddir, "2026-11-19T10:04:55", "--from-run", runA)
        t = open(os.path.join(ddir, "DEC-20261119-100455.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("manifest without source leaves the Source placeholder", "- Source: <user-prompt" in t)
        before = sorted(os.listdir(ddir))
        r = run_new(ddir, "2026-11-19T10:04:58", "--edge", "luck")
        check("bad --edge refused without claiming an id", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
        r = run_new(ddir, "2026-11-19T10:04:58", "--source", "telepathy")
        check("bad --source refused without claiming an id", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
        r = run_new(ddir, "2026-11-19T10:05:00", "--model", "bad model")
        check("bad --model refused without claiming an id", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
        r = run_new(ddir, "2026-11-19T10:05:00", "--prompt-sha", "ZZ")
        check("bad --prompt-sha refused without claiming an id", r.returncode != 0 and sorted(os.listdir(ddir)) == before)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_check_rules():
    tmp = tempfile.mkdtemp()
    try:
        def verdict(dec_id, date, **kw):
            d = os.path.join(tmp, dec_id)
            write(d, dec_id, entry_text(dec_id, date, **kw))
            return dl.check_dir(d, None)

        pre = "DEC-20261111-105908"
        n, e = verdict(pre, "2026-11-11")
        check("pre-cutoff without v2 passes", not e, str(e))
        n, e = verdict(pre, "2026-11-11", v2=["- Trigger: ENR.DE close <= 122 EUR -> BUY", "- Kill: ENR.DE weekly-close < 95 EUR"])
        check("pre-cutoff valid v2 passes", not e, str(e))
        n, e = verdict(pre, "2026-11-11", v2=["- Trigger: ENR.DE close ~ 122 EUR"])
        check("pre-cutoff malformed Trigger fails", any("Trigger" in x for x in e), str(e))
        n, e = verdict(pre, "2026-11-11", outcome="superseded by DEC-1")
        check("pre-cutoff free-text Outcome still passes", not e, str(e))

        post = "DEC-20261113-100000"
        good = ["- Horizon-days: 180", "- Trigger: ENR.DE close <= 122 EUR -> BUY",
                "- Kill: ENR.DE weekly-close < 95 EUR", "- Run-mode: committee"]
        n, e = verdict(post, "2026-11-13", v2=good)
        check("post-cutoff valid WAIT-FOR passes", not e, str(e))
        n, e = verdict(post, "2026-11-13", v2=["- Horizon-days: 180", "- Run-mode: committee"])
        check("post-cutoff WAIT-FOR w/o Trigger fails", any("WAIT-FOR requires" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-13", stance="BUY 2% NAV", v2=["- Horizon-days: 180", "- Run-mode: committee"])
        check("post-cutoff BUY w/o Kill fails", any("BUY requires" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-13", stance="HOLD 3%", v2=["- Horizon-days: 180", "- Run-mode: committee"])
        check("post-cutoff HOLD w/o Kill fails", any("HOLD requires" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-13", stance="BUY 2% NAV", v2=["- Horizon-days: 180", "- Run-mode: none",
                                                                     "- Kill: X weekly-close < 5 USD"])
        check("post-cutoff valid BUY passes", not e, str(e))
        n, e = verdict(post, "2026-11-13", v2=["- Trigger: ENR.DE close <= 122 EUR"])
        check("post-cutoff missing Horizon/Run-mode fails",
              any("Horizon-days" in x for x in e) and any("Run-mode" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-13", v2=good + ["- Horizon-days: 5"])
        check("post-cutoff duplicate Horizon fails", any("duplicate" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-13", v2=good, outcome="reviewed: fine")
        check("post-cutoff bad Outcome token fails", any("Outcome must start" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-13", v2=good, outcome="superseded:DEC-20261114-090000 re-underwrite")
        check("post-cutoff superseded:<id> passes", not e, str(e))
        n, e = verdict(post, "2026-11-13", typ="process", ticker="", ref="", stance="", review_by="", v2=[])
        check("post-cutoff process entry needs no v2", not any("Horizon" in x or "Run-mode" in x for x in e), str(e))
        # a v2 line placed after Decision is misplaced
        d = os.path.join(tmp, "misplaced")
        txt = entry_text(post, "2026-11-13", v2=good).replace("- Outcome: open", "- Run-mode: committee\n- Outcome: open")
        write(d, post, txt)
        n, e = dl.check_dir(d, None)
        check("misplaced v2 line flagged", any("duplicate" in x or "must sit" in x for x in e), str(e))
        check("MACHINE_V2_FROM", dl.MACHINE_V2_FROM == "DEC-20261112-000000")

        # --- v3: probability lines ---------------------------------------------------
        v3 = "DEC-20261116-090000"
        n, e = verdict(v3, "2026-11-16", v2=good)
        check("v3 WAIT-FOR without P-thesis fails", any("requires '- P-thesis" in x for x in e), str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6"])
        check("P-fill: WAIT-FOR with a price Trigger, at/after cutoff, without P-fill fails",
              any("requires '- P-fill" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-13", v2=good + ["- P-thesis: 0.6"])
        check("P-fill: same entry before the cutoff passes", not e, str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- P-fill: 0.4"])
        check("v3 WAIT-FOR with P-thesis + P-fill passes", not e, str(e))
        n, e = verdict(v3, "2026-11-16", v2=["- Horizon-days: 180", "- Run-mode: committee", "- P-thesis: 0.6",
                                              "- Trigger: event: Q3 print 2026-12-01, margin > 70%"])
        check("P-fill not required for an event-only WAIT-FOR", not e, str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- P-fill: 1.5"])
        check("P-fill outside [0,1] fails", any("P-fill must be" in x for x in e), str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- P-fill: 0.4", "- P-baseline: 55%"])
        check("P-baseline malformed fails", any("P-baseline must be" in x for x in e), str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- P-fill: 0.4", "- P-baseline: 0.55"])
        check("P-baseline in [0,1] passes", not e, str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- P-fill: 0.4", "- P-fill: 0.5"])
        check("duplicate P-fill fails", any("duplicate" in x for x in e), str(e))
        pf = ds.parse_machine_v2(good + ["- P-fill: 0.4", "- P-baseline: 0.55"])
        check("parse: p_fill / p_baseline, None when absent", pf["p_fill"] == 0.4 and pf["p_baseline"] == 0.55
              and ds.parse_machine_v2(good)["p_fill"] is None and ds.parse_machine_v2(good)["p_baseline"] is None)
        check("P12M_FROM equals SEMANTIC_FROM; basis by id", ds.P12M_FROM == dl.SEMANTIC_FROM
              and ds.p_thesis_basis("DEC-20261116-000000") == "12m" and ds.p_thesis_basis("DEC-20261112-165943") == "horizon"
              and ds.p_thesis_basis("DEC-901") == "horizon" and ds.FILL_WINDOW_DAYS == 90)
        n, e = verdict(v3, "2026-11-16", stance="WATCH", v2=["- Horizon-days: 90", "- Run-mode: none"])
        check("v3 WATCH needs no P-thesis", not e, str(e))
        full = good + ["- P-thesis: 0.6", "- Scenarios: bull 170 (0.25) | base 130 (0.45) | bear 90 (0.30) EUR",
                       "- Fair-value: 110 / 128 / 150 EUR", "- User-prior: asked whether to buy now"]
        full = full + ["- P-fill: 0.4"]
        n, e = verdict(v3, "2026-11-16", v2=full)
        check("v3 full probability block passes", not e, str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 60%"])
        check("v3 P-thesis as a percent fails", any("P-thesis must be" in x for x in e), str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- Scenarios: bull 170 (0.25) | bear 90 (0.30) EUR"])
        check("v3 scenarios not summing to 1 fail", any("sum to" in x for x in e), str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- Fair-value: 150 / 128 / 110 EUR"])
        check("v3 descending fair value fails", any("ascending" in x for x in e), str(e))
        n, e = verdict(v3, "2026-11-16", v2=good + ["- P-thesis: 0.6", "- Fair-value: 110 / 128 / 150 USD"])
        check("v3 fair value in the wrong currency fails", any("currency USD" in x for x in e), str(e))
        n, e = verdict(pre, "2026-11-11", v2=["- P-thesis: 0.6"])
        check("pre-cutoff P-thesis is optional but accepted", not e, str(e))
        check("MACHINE_V3_FROM is after V2", dl.MACHINE_V3_FROM > dl.MACHINE_V2_FROM)
        v = ds.parse_machine_v2(full)
        check("parse: p_thesis / scenarios / fair_value / user_prior",
              v["p_thesis"] == 0.6 and [r["name"] for r in v["scenarios"]] == ["bull", "base", "bear"]
              and v["scenario_ccy"] == "EUR" and v["fair_value"] == {"p25": 110.0, "p50": 128.0, "p75": 150.0, "ccy": "EUR"}
              and v["user_prior"] == "asked whether to buy now", str(v))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_real_decisions():
    ddir, log = os.path.join(ROOT, "decisions"), os.path.join(ROOT, "DECISION_LOG.md")
    n, errs = dl.check_dir(ddir, log if os.path.isfile(log) else None)
    check("real decisions/ check ok", not errs and n >= 93, f"n={n} errs={errs[:2]}")
    r = subprocess.run([sys.executable, "decision_log.py", "check"], cwd=TOOLS, capture_output=True, text=True)
    out = json.loads(r.stdout) if r.returncode == 0 else {}
    check("CLI check exit 0, checked>=93", r.returncode == 0 and out.get("ok") and out.get("checked", 0) >= 93)


# --------------------------------------------------------------------------- sweep / close
def test_weekly_and_eval():
    s = series("2026-11-02", "2026-11-18", lambda i, d: 100.0)
    w = dr.weekly_closes(s, datetime.date(2026, 11, 20))
    check("weekly: last bar per ISO week, partial final week dropped",
          [d.strftime("%m-%d") for d in w.index] == ["11-06", "11-13"], str(list(w.index)))
    w2 = dr.weekly_closes(s, datetime.date(2026, 11, 23))
    check("weekly: week complete once past its Sunday", [d.strftime("%m-%d") for d in w2.index][-1] == "11-18")

    line = ds.parse_machine_v2(["- Trigger: ENR.DE close <= 122 EUR -> BUY"])["triggers"][0]
    px = series("2026-11-11", "2026-12-15", lambda i, d: 130.0 - i)  # 122 on i=8
    r = dr.eval_price_line(line, px, datetime.date(2026, 11, 11), datetime.date(2026, 12, 15))
    check("trigger fires on first close <= level", r["fired"] is True and r["first_date"] == "2026-11-23"
          and r["close"] == 122.0, str(r))
    r = dr.eval_price_line(line, px, datetime.date(2026, 11, 11), datetime.date(2026, 11, 20))
    check("trigger not fired before the date", r["fired"] is False and r["first_date"] is None)
    r = dr.eval_price_line(line, px[:0], datetime.date(2026, 11, 11), datetime.date(2026, 11, 20))
    check("empty series -> gap, fired None", r["fired"] is None and r["gap"])

    kill = ds.parse_machine_v2(["- Kill: ENR.DE weekly-close < 95 EUR"])["kills"][0]
    # dips to 90 on a Tuesday but closes the week at 100 -> not a weekly-close breach
    dip = series("2026-11-09", "2026-11-20", lambda i, d: 90.0 if d.weekday() == 1 else 100.0)
    r = dr.eval_price_line(kill, dip, datetime.date(2026, 11, 9), datetime.date(2026, 11, 22))
    check("weekly-close kill ignores intraweek dip", r["fired"] is False, str(r))
    brk = series("2026-11-09", "2026-11-20", lambda i, d: 90.0 if d >= pd.Timestamp("2026-11-13") else 100.0)
    r = dr.eval_price_line(kill, brk, datetime.date(2026, 11, 9), datetime.date(2026, 11, 22))
    check("weekly-close kill fires on the Friday", r["fired"] is True and r["first_date"] == "2026-11-13", str(r))
    # an entry logged mid-week: daily bars exist but no week has completed -> pending, NOT a data gap
    r = dr.eval_price_line(kill, dip, datetime.date(2026, 11, 18), datetime.date(2026, 11, 19))
    check("weekly-close with no completed week yet is pending, not a gap",
          r["fired"] is False and r["gap"] is None and "completed week" in r.get("pending", ""), str(r))
    # an entry logged today before any bar exists -> pending; the same empty window weeks later -> gap
    r = dr.eval_price_line(line, px, datetime.date(2026, 12, 16), datetime.date(2026, 12, 17))
    check("young empty window is pending, not a gap", r["fired"] is False and r["gap"] is None and r.get("pending"), str(r))
    r = dr.eval_price_line(line, px, datetime.date(2026, 12, 16), datetime.date(2027, 1, 20))
    check("old empty window is a data gap", r["fired"] is None and "observations between" in (r["gap"] or ""), str(r))

    for ccy, ticker, expect_gap in (("USD", "ENR.DE", True), ("GBP", "RR.L", True),
                                    ("GBp", "RR.L", False), ("EUR", "ENR.DE", False), ("GBp", "ENR.DE", True)):
        ln = {"raw": f"{ticker} close < 500 {ccy}", "ticker": ticker, "series": "close", "op": "<",
              "level": 500.0, "ccy": ccy, "kind": "price", "token": None}
        r = dr.eval_price_line(ln, px, datetime.date(2026, 11, 11), datetime.date(2026, 12, 15))
        check(f"ccy {ccy} vs {ticker}", bool(r["gap"] and "currency mismatch" in r["gap"]) == expect_gap
              and (r["fired"] is None) == expect_gap, str(r))


def test_sweep():
    tmp = tempfile.mkdtemp()
    try:
        d = os.path.join(tmp, "decisions")
        px = {"ENR.DE": series("2026-11-11", "2026-12-15", lambda i, dt: 130.0 - i),
              "FLAT": series("2026-11-01", "2026-12-15", lambda i, dt: 50.0)}
        calls = []

        def fake(tk, start):
            calls.append(tk)
            if tk == "BOOM":
                raise RuntimeError("network down")
            return px[tk]
        write(d, "DEC-20261111-100000", entry_text(
            "DEC-20261111-100000", "2026-11-11", v2=[
                "- Horizon-days: 365", "- Trigger: ENR.DE close <= 122 EUR -> BUY",
                "- Trigger: event: Q1 FY27 print shows >=5 GW", "- Kill: ENR.DE weekly-close < 50 EUR",
                "- Run-mode: committee"]))
        write(d, "DEC-20261111-100001", entry_text(      # kill fires (Fri 11-20 weekly close 123 < 125)
            "DEC-20261111-100001", "2026-11-11", v2=["- Kill: ENR.DE weekly-close < 125 EUR"], review_by="2027-02-01"))
        write(d, "DEC-20261105-100000", entry_text(      # overdue, no v2 -> review, no price eval
            "DEC-20261105-100000", "2026-11-05", ticker="NOPE", review_by="2026-12-01"))
        write(d, "DEC-20261105-100001", entry_text(      # overdue + horizon elapsed + nothing fired -> expired
            "DEC-20261105-100001", "2026-11-05", ticker="FLAT", review_by="2026-12-01",
            v2=["- Horizon-days: 30", "- Kill: FLAT close < 10 USD"]))
        write(d, "DEC-20261105-100002", entry_text(      # currency gap
            "DEC-20261105-100002", "2026-11-05", v2=["- Kill: ENR.DE close < 100 USD"], review_by="2027-03-01"))
        write(d, "DEC-20261105-100003", entry_text(      # network failure degrades
            "DEC-20261105-100003", "2026-11-05", ticker="BOOM", review_by="2027-03-01",
            v2=["- Kill: BOOM close < 1 USD"]))
        write(d, "DEC-20261105-100004", entry_text(      # not overdue, no lines: skipped unless --all
            "DEC-20261105-100004", "2026-11-05", ticker="FLAT", review_by="2027-06-01"))
        write(d, "DEC-20261105-100005", entry_text(      # closed already
            "DEC-20261105-100005", "2026-11-05", review_by="2026-11-20", outcome="killed: stop"))
        before = {f: open(os.path.join(d, f), "rb").read() for f in os.listdir(d)}
        res = dr.sweep(d, "2026-12-15", closes_fn=fake)
        rows = {r["id"]: r for r in res["entries"]}
        check("sweep skips non-open and not-due/no-lines entries",
              set(rows) == {"DEC-20261111-100000", "DEC-20261111-100001", "DEC-20261105-100000",
                            "DEC-20261105-100001", "DEC-20261105-100002", "DEC-20261105-100003"}, str(sorted(rows)))
        a = rows["DEC-20261111-100000"]
        check("trigger fired + event listed + proposed triggered",
              a["triggers"][0]["fired"] is True and a["triggers"][0]["first_date"] == "2026-11-23"
              and a["triggers"][0]["token"] == "BUY" and a["kills"][0]["fired"] is False
              and a["events"] == ["Q1 FY27 print shows >=5 GW"] and a["proposed_outcome"] == "triggered", str(a))
        b = rows["DEC-20261111-100001"]
        check("weekly kill fired -> proposed killed", b["kills"][0]["fired"] is True
              and b["kills"][0]["first_date"] == "2026-11-20" and b["proposed_outcome"] == "killed", str(b))
        c = rows["DEC-20261105-100000"]
        check("overdue no-v2 -> review, no price eval", c["proposed_outcome"] == "review" and c["overdue_days"] == 14
              and c["triggers"] == [] and "NOPE" not in calls and c.get("note"), str(c))
        e = rows["DEC-20261105-100001"]
        check("overdue + horizon elapsed -> expired", e["proposed_outcome"] == "expired" and e["horizon_elapsed"], str(e))
        g = rows["DEC-20261105-100002"]
        check("currency mismatch -> gap, never evaluated", g["kills"][0]["fired"] is None
              and "currency mismatch" in g["gap"] and g["proposed_outcome"] == "open", str(g))
        h = rows["DEC-20261105-100003"]
        check("network failure degrades to gap", "network down" in h["gap"] and h["kills"][0]["fired"] is None
              and h["proposed_outcome"] == "open", str(h))
        check("summary counts", res["summary"] == {"triggered": 1, "killed": 1, "review": 1, "expired": 1, "open": 2},
              str(res["summary"]))
        res_all = dr.sweep(d, "2026-12-15", include_all=True, closes_fn=fake)
        check("--all adds not-due entry", "DEC-20261105-100004" in {r["id"] for r in res_all["entries"]})
        check("sweep is read-only", before == {f: open(os.path.join(d, f), "rb").read() for f in os.listdir(d)})
        dg = dr.digest(d, "2026-12-15", closes_fn=fake)
        lap = {r["id"]: r.get("proposed_outcome") for r in dg["lapsed"]}
        check("digest: lapsed rows carry the mechanical proposal (review / expired)",
              lap.get("DEC-20261105-100000") == "review" and lap.get("DEC-20261105-100001") == "expired", str(lap))
        md = dr.render_digest_md(dg)
        check("digest markdown: Proposed column and how to accept it",
              "| Proposed |" in md and "decision_review.py close <ID>" in md)
        check("digest is read-only", before == {f: open(os.path.join(d, f), "rb").read() for f in os.listdir(d)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_close():
    tmp = tempfile.mkdtemp()
    try:
        d = os.path.join(tmp, "decisions")
        did = "DEC-20261111-100000"
        for eol in ("\r\n", "\n"):
            write(d, did, entry_text(did, "2026-11-11", eol=eol))
            p = os.path.join(d, did + ".md")
            old = open(p, "rb").read()
            res = dr.close_entry(d, did, "killed: weekly close 94 on 2026-12-04")
            new = open(p, "rb").read()
            exp = old.replace(b"- Outcome: open", b"- Outcome: killed: weekly close 94 on 2026-12-04")
            check(f"close rewrites only Outcome line ({'CRLF' if eol == chr(13) + chr(10) else 'LF'})",
                  new == exp and res["old"] == "- Outcome: open" and old != new)
        before = open(p, "rb").read()
        for bad in ("reviewed fine", "", "closed", "superseded by DEC-20261113-100000"):
            try:
                dr.close_entry(d, did, bad)
                ok = False
            except ValueError:
                ok = True
            check(f"close refuses bad token {bad!r}", ok)
        check("close with bad token leaves file untouched", open(p, "rb").read() == before)
        for bad_id, exc in (("DEC-054", ValueError), ("DEC-20261111-999999", FileNotFoundError), ("nope", ValueError)):
            try:
                dr.close_entry(d, bad_id, "open")
                ok = False
            except exc as ex:
                ok = True
                if bad_id == "DEC-054":
                    ok = "DECISION_LOG.md" in str(ex)
            check(f"close refuses {bad_id}", ok)
        dr.close_entry(d, did, "superseded:DEC-20261113-100000 re-underwrite")
        check("close accepts superseded:<id>", b"- Outcome: superseded:DEC-20261113-100000 re-underwrite" in open(p, "rb").read())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- watcher
def _fake_px(table):
    """closes_fn that RESPECTS `start` (unlike a fixed-series fake): only bars >= start come back."""
    calls = []

    def fn(tk, start):
        calls.append((tk, start))
        if tk not in table:
            raise RuntimeError("network down")
        s = table[tk]
        return s[s.index >= pd.Timestamp(start)]
    fn.calls = calls
    return fn


def _watch_dir(tmp, entries):
    ddir = os.path.join(tmp, "decisions")
    for dec_id, date, kw in entries:
        write(ddir, dec_id, entry_text(dec_id, date, review_by="2027-12-31", **kw))
    return ddir


def test_watcher_window_and_after():
    tmp = tempfile.mkdtemp()
    try:
        path = {0: 100.0, 1: 97.0, 2: 94.0, 3: 98.0}
        table = {"XXX": series("2026-11-02", "2026-11-20", lambda i, d: path.get(i, 110.0))}  # low 94 on 11-04
        fn = _fake_px(table)
        ddir = _watch_dir(tmp, [
            ("DEC-20261102-100000", "2026-11-02", dict(ticker="XXX", ref="100 USD", v2=["- Trigger: XXX close <= 95 USD -> BUY"])),
            ("DEC-20261110-100000", "2026-11-10", dict(ticker="XXX", ref="110 USD", v2=["- Trigger: XXX close <= 95 USD -> BUY"]))])
        d = dr.digest(ddir, "2026-11-20", closes_fn=fn)
        check("window: old entry sees a hit made before the newer entry's date",
              [(r["id"], r["first_date"]) for r in d["fired"]] == [("DEC-20261102-100000", "2026-11-04")], str(d["fired"]))
        check("window: ticker fetched once, from the earliest entry date",
              fn.calls == [("XXX", datetime.date(2026, 11, 2))], str(fn.calls))

        # after: window starts at max(entry, after)
        ln = ds.parse_machine_v2(["- Trigger: XXX close <= 95 USD -> BUY | after: 2026-11-05 | requires: print-gate, halt-adds-lift"])["triggers"][0]
        check("after/requires parsed", ln["after"] == "2026-11-05" and ln["requires"] == ["print-gate", "halt-adds-lift"]
              and ln["level"] == 95.0 and ln["token"] == "BUY", str(ln))
        r = dr.eval_price_line(ln, table["XXX"], datetime.date(2026, 11, 2), datetime.date(2026, 11, 20))
        check("after: a hit before the after date does not fire", r["fired"] is False, str(r))
        r = dr.eval_price_line(ln, table["XXX"], datetime.date(2026, 11, 2), datetime.date(2026, 11, 4))
        check("after in the future: not active, no gap", r["fired"] is False and r["gap"] is None, str(r))
        ln2 = ds.parse_machine_v2(["- Trigger: XXX close <= 95 USD | after: 2026-11-03"])["triggers"][0]
        r = dr.eval_price_line(ln2, table["XXX"], datetime.date(2026, 11, 2), datetime.date(2026, 11, 20))
        check("after: a hit after the after date fires", r["fired"] is True and r["first_date"] == "2026-11-04", str(r))
        reg = ds.parse_machine_v2(["- Trigger: ENR.DE close <= 122 EUR -> BUY"])["triggers"][0]
        check("no suffix parses as before (after None, requires [])", reg["after"] is None and reg["requires"] == []
              and reg["raw"] == "ENR.DE close <= 122 EUR -> BUY")

        def errs(*lines):
            return ds.parse_machine_v2(list(lines))["errors"]
        check("suffix errors", bool(errs("- Trigger: A close < 5 USD | after: 2026-13-01"))
              and bool(errs("- Trigger: A close < 5 USD | after: soon"))
              and bool(errs("- Trigger: A close < 5 USD | requires: a b!"))
              and bool(errs("- Trigger: A close < 5 USD | requires:"))
              and bool(errs("- Trigger: A close < 5 USD | when: x"))
              and bool(errs("- Trigger: A close < 5 USD | after: 2026-11-01 | after: 2026-11-02"))
              and not errs("- Kill: A close < 5 USD | requires: x | after: 2026-11-01"))
        real = os.path.join(ROOT, "decisions", "DEC-20261112-165943.md")
        pe = ds._parse_lines(open(real, encoding="utf-8").read().splitlines())[0]["v2"]
        t = pe["triggers"][1]
        check("real v2 entry parses identically (no suffix)", not pe["errors"] and (
            t["raw"], t["ticker"], t["op"], t["level"], t["ccy"], t["token"], t["after"], t["requires"])
            == ("NVDA close <= 160 USD -> BUY", "NVDA", "<=", 160.0, "USD", "BUY", None, []), str(t))

        # requires -> unconfirmed item + MD note; propose_outcome
        ddir2 = _watch_dir(os.path.join(tmp, "b"), [
            ("DEC-20261102-100000", "2026-11-02", dict(ticker="XXX", ref="100 USD", v2=[
                "- Trigger: XXX close <= 95 USD -> BUY | requires: print-gate, halt-adds-lift"]))])
        d = dr.digest(ddir2, "2026-11-20", closes_fn=fn)
        it = d["fired"][0]
        check("requires echoed: unconfirmed + tokens", it["unconfirmed"] is True and it["requires"] == ["print-gate", "halt-adds-lift"], str(it))
        check("markdown says confirm before acting", "confirm before acting: print-gate, halt-adds-lift" in dr.render_digest_md(d))
        fired_req = {"fired": True, "requires": ["a"]}
        check("propose_outcome: all fired triggers have requires -> price-hit-unconfirmed",
              dr.propose_outcome([], [fired_req], False, False) == "price-hit-unconfirmed"
              and dr.propose_outcome([], [fired_req, {"fired": True}], False, False) == "triggered"
              and dr.propose_outcome([{"fired": True}], [fired_req], False, False) == "killed"
              and not ds.outcome_valid("price-hit-unconfirmed"))
        sw = dr.sweep(ddir2, "2026-11-20", closes_fn=fn)
        check("sweep proposes price-hit-unconfirmed", sw["entries"][0]["proposed_outcome"] == "price-hit-unconfirmed", str(sw["summary"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_watcher_plan_cancel_unchecked_since():
    tmp = tempfile.mkdtemp()
    try:
        drop = {0: 100.0, 1: 100.0, 2: 90.0}   # falls to 90 on 11-04, stays
        far_then_near = lambda i, d: 100.0 if d < pd.Timestamp("2026-11-12") else 91.0
        table = {"KIL": series("2026-11-02", "2026-11-20", lambda i, d: drop.get(i, 90.0)),
                 "NEA": series("2026-11-02", "2026-11-20", far_then_near),
                 "GAT": series("2026-11-02", "2026-11-20", lambda i, d: 100.0)}
        fn = _fake_px(table)
        ddir = _watch_dir(tmp, [
            ("DEC-20261102-100000", "2026-11-02", dict(ticker="KIL", ref="100 USD", stance="WAIT-FOR 0%", v2=["- Kill: KIL close < 95 USD"])),
            ("DEC-20261102-100001", "2026-11-02", dict(ticker="KIL", ref="100 USD", stance="HOLD 2%", v2=["- Kill: KIL close < 95 USD"])),
            ("DEC-20261102-100002", "2026-11-02", dict(ticker="KIL", ref="100 USD", stance="WATCH", v2=["- Kill: KIL close < 95 USD"])),
            ("DEC-20261102-100003", "2026-11-02", dict(ticker="NEA", ref="100 USD", v2=["- Trigger: NEA close <= 90 USD -> BUY"])),
            ("DEC-20261102-100004", "2026-11-02", dict(ticker="GAT", ref="100 USD", stance="HOLD 1%", v2=[
                "- Kill: event: Q3 print 2026-11-10, margin < 5%"])),
            ("DEC-20261102-100005", "2026-11-02", dict(ticker="KIL", ref="100 USD", v2=["- Trigger: KIL close <= 92 USD -> BUY"]))])
        d = dr.digest(ddir, "2026-11-20", closes_fn=fn)
        ids = lambda k: sorted(r["id"][-1] for r in d[k])
        check("plan_cancel: Kill on WAIT-FOR / WATCH is not a stop", ids("plan_cancel") == ["0", "2"] and ids("stop_hit") == ["1"],
              f"{ids('plan_cancel')} {ids('stop_hit')}")
        check("plan_cancel counted and rendered", d["counts"]["plan_cancel"] == 2
              and "## PLAN-CANCEL LEVEL HIT (no position under this entry) (2)" in dr.render_digest_md(d))
        check("no since -> everything new, actionable_new == actionable",
              all(r["new"] for k in ("fired", "stop_hit", "plan_cancel", "near", "gate_checks_due") for r in d[k])
              and d["actionable_new"] == d["actionable"] and d["since"] is None, f"{d['actionable_new']} {d['actionable']}")

        def new_of(key, since, dec):
            dd = dr.digest(ddir, "2026-11-20", closes_fn=fn, since=since)
            return [r["new"] for r in dd[key] if r["id"].endswith(dec)]
        check("stop_hit: new = first hit on/after since", new_of("stop_hit", "2026-11-04", "1") == [True]
              and new_of("stop_hit", "2026-11-05", "1") == [False])
        check("fired: new = first hit on/after since", new_of("fired", "2026-11-04", "5") == [True]
              and new_of("fired", "2026-11-05", "5") == [False])
        check("plan_cancel follows the fired rule", new_of("plan_cancel", "2026-11-04", "0") == [True]
              and new_of("plan_cancel", "2026-11-05", "0") == [False])
        check("gate: new = gate date after since", new_of("gate_checks_due", "2026-11-09", "4") == [True]
              and new_of("gate_checks_due", "2026-11-10", "4") == [False])
        check("near: new only if NOT near at since", new_of("near", "2026-11-10", "3") == [True]    # 100 -> not near then
              and new_of("near", "2026-11-16", "3") == [False]                                       # 91 -> already near
              and new_of("near", "2026-11-01", "3") == [True])                                       # no data at since
        dd = dr.digest(ddir, "2026-11-20", closes_fn=fn, since="2026-11-16")
        check("actionable_new < actionable once since is set", dd["actionable_new"] < dd["actionable"] and dd["since"] == "2026-11-16",
              f"{dd['actionable_new']} {dd['actionable']}")
        md = dr.render_digest_md(dd)
        check("markdown marks NEW and lists new first", "NEW" in md and "New since 2026-11-16" in md)

        # unchecked
        ddir2 = _watch_dir(os.path.join(tmp, "u"), [
            ("DEC-20261102-100000", "2026-11-02", dict(ticker="GONE", ref="1 USD", v2=["- Trigger: GONE close <= 1 USD -> BUY"])),
            ("DEC-20261102-100001", "2026-11-02", dict(ticker="KIL", ref="100 USD", stance="HOLD 1%", v2=["- Kill: KIL close < 10 EUR"]))])
        d = dr.digest(ddir2, "2026-11-20", closes_fn=fn, since="2026-11-19")
        u = {r["id"][-1]: r for r in d["unchecked"]}
        check("unchecked: fetch failure and currency mismatch listed with reasons",
              set(u) == {"0", "1"} and "network down" in u["0"]["reason"] and u["0"]["fetch_failure"] is True
              and "currency mismatch" in u["1"]["reason"] and u["1"]["fetch_failure"] is False
              and all(x["new"] and x["kind"] and x["line"] and x["tickers"] for x in d["unchecked"]), str(d["unchecked"]))
        check("unchecked counted in counts/actionable/actionable_new", d["counts"]["unchecked"] == 2 and d["actionable"] == 2
              and d["actionable_new"] == 2 and "## UNCHECKED (could not evaluate - treat as unmonitored) (2)" in dr.render_digest_md(d))

        # CLI --fail-on-unchecked: outputs written first, exit 2 only for a fetch/no-data failure
        import contextlib
        import io

        def cli(dirname, *extra, boom=True):
            out_json = os.path.join(tmp, "o.json")
            orig_hist, orig_argv = dr.yf_history, sys.argv

            def hist(t, period="2y", interval="1d"):
                if boom:
                    raise RuntimeError("network down")
                return pd.DataFrame({"Close": table["KIL"]})
            dr.yf_history = hist
            sys.argv = ["decision_review.py", "digest", "--dir", dirname, "--no-legacy", "--asof", "2026-11-20",
                        "--out", out_json, "--md", os.path.join(tmp, "o.md"), *extra]
            code = 0
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    dr.main()
            except SystemExit as ex:
                code = ex.code
            finally:
                dr.yf_history, sys.argv = orig_hist, orig_argv
            return code, os.path.isfile(out_json) and os.path.isfile(os.path.join(tmp, "o.md"))
        check("CLI: fetch failure + --fail-on-unchecked -> exit 2, outputs written", cli(ddir2, "--fail-on-unchecked") == (2, True))
        check("CLI: fetch failure without the flag -> exit 0", cli(ddir2) == (0, True))
        only_ccy = _watch_dir(os.path.join(tmp, "c"), [
            ("DEC-20261102-100001", "2026-11-02", dict(ticker="KIL", ref="100 USD", stance="HOLD 1%", v2=["- Kill: KIL close < 10 EUR"]))])
        check("CLI: currency mismatch alone does not fail the job", cli(only_ccy, "--fail-on-unchecked", boom=False) == (0, True))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_lapsed_duplicate_ids():
    d = {"asof": "2026-11-20", "open_entries": 2, "fired_prose": [
        {"id": "DEC-054", "tickers": "AAA", "line": "AAA close <= 5 USD", "first_date": "2026-11-01"}],
        "lapsed": [{"id": "DEC-054", "tickers": "AAA", "stance": "BUY", "review_by": "2026-10-01", "overdue_days": 50},
                   {"id": "DEC-054", "tickers": "BBB", "stance": "BUY", "review_by": "2026-10-01", "overdue_days": 50}]}
    sc = {"entries": [{"id": "DEC-054", "tickers": "AAA", "status": "scored", "return_gbp_pct": 4.0, "excess_pct": 1.0, "right": True},
                      {"id": "DEC-054", "tickers": "BBB", "status": "scored", "return_gbp_pct": -7.0, "excess_pct": -2.0, "right": False}]}
    rows = [ln for ln in dr.render_lapsed_md(d, sc).splitlines() if ln.startswith("| DEC-054")]
    check("lapsed: duplicate legacy ids keep their own evaluation (by id + tickers)",
          len(rows) == 2 and "check fill: AAA close <= 5 USD" in rows[0] and "-7.0" in rows[1] and "close-wrong" in rows[1]
          and "+4.0" not in rows[1], str(rows))


def test_semantic_check():
    tmp = tempfile.mkdtemp()
    try:
        post = "DEC-20261117-100000"
        base = ["- Horizon-days: 180", "- P-thesis: 0.6", "- P-fill: 0.4", "- Run-mode: committee", "- Kill: ENR.DE weekly-close < 95 EUR"]
        n = [0]

        def verdict(dec_id, date, lines, **kw):
            n[0] += 1
            d = os.path.join(tmp, f"d{n[0]}")
            write(d, dec_id, entry_text(dec_id, date, v2=lines, **kw))
            return dl.check_dir(d, None)[1]
        good = base + ["- Trigger: ENR.DE close <= 122 EUR -> BUY | after: 2026-11-18 | requires: print-gate, halt-adds-lift"]
        e = verdict(post, "2026-11-17", good)
        check("semantic: valid after/requires line passes", not e, str(e))
        e = verdict(post, "2026-11-17", base + ["- Trigger: ENR.DE close <= 122 USD -> BUY"])
        check("semantic: currency vs quote currency", any("currency USD" in x for x in e), str(e))
        e = verdict(post, "2026-11-17", base + ["- Trigger: RR.L close <= 122 GBP -> BUY"])
        check("semantic: GBP on a .L line is wrong", any("GBP" in x for x in e), str(e))
        e = verdict(post, "2026-11-17", base + ["- Trigger: OTHER close <= 1 EUR -> BUY"])
        check("semantic: ticker must be listed in Ticker(s)", any("not listed in Ticker(s)" in x for x in e), str(e))
        e = verdict(post, "2026-11-17", base + ["- Trigger: ENR.DE close <= 122 EUR | after: 2026-11-16"])
        check("semantic: after before the entry date fails", any("before the entry date" in x for x in e), str(e))
        e = verdict(post, "2026-11-17", base + ["- Trigger: ENR.DE close <= 122 EUR | requires: bad token!"])
        check("semantic: malformed requires fails", any("requires" in x for x in e), str(e))
        e = verdict(post, "2026-11-17", base + ["- Trigger: ENR.DE close <= 122 EUR | after: 2026-02-30"])
        check("semantic: invalid after date fails", any("after" in x for x in e), str(e))
        old = "DEC-20261113-100000"
        e = verdict(old, "2026-11-13", ["- Horizon-days: 180", "- Run-mode: committee", "- Kill: ENR.DE weekly-close < 95 EUR",
                                        "- Trigger: OTHER close <= 1 USD -> BUY"])
        check("semantic: entries before SEMANTIC_FROM are exempt", not e, str(e))
        check("SEMANTIC_FROM constant", dl.SEMANTIC_FROM == "DEC-20261116-000000")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- scoring
def with_prices(table, fn):
    """Run fn with ds.yf_history serving `table[ticker]` (a Close Series) offline."""
    orig = ds.yf_history

    def fake(t, period="2y", interval="1d"):
        if t not in table:
            raise ValueError(f"No price data for {t}")
        return pd.DataFrame({"Close": table[t]})
    ds.yf_history = fake
    try:
        return fn()
    finally:
        ds.yf_history = orig


def parsed(dec_id, date, **kw):
    return ds._parse_lines(entry_text(dec_id, date, **kw).splitlines())[0]


def test_scoring():
    aaa = series("2026-10-30", "2027-02-26", lambda i, d: 100.0 + i)          # +1/bar
    spy = series("2026-10-30", "2027-02-26", lambda i, d: 400.0 * (1.001 ** i))
    table = {"AAA": aaa, "SPY": spy, "QQQ": series("2026-10-30", "2027-02-26", lambda i, d: 200.0),
             "ENR.DE": aaa, "RR.L": aaa}

    def score(e, asof="2027-02-20"):
        errs = []
        with_prices(table, lambda: ds.score_entry(e, errs, asof))
        return e

    base = dict(ticker="AAA", ref="100.00 USD", stance="BUY 2%")
    e = score(parsed("DEC-20261102-100000", "2026-11-02", **base, v2=["- Horizon-days: 10", "- Kill: AAA close < 1 USD"]))
    end = pd.Timestamp("2026-11-12")
    exp = (float(aaa[end]) / 100.0 - 1) * 100
    check("scored at entry+horizon, not asof", e["score_date"] == "2026-11-12" and e["horizon"] == "10d"
          and abs(e["pct_move_since_ref"] - round(exp, 2)) < 0.01 and e["horizon_elapsed"] is True, str(e))
    e = score(parsed("DEC-20261102-100001", "2026-11-02", **base, v2=["- Horizon-days: 100"]), asof="2026-11-12")
    check("asof before horizon end -> scored at asof", e["score_date"] == "2026-11-12" and e["horizon_elapsed"] is False)
    e = score(parsed("DEC-20261102-100002", "2026-11-02", **base))
    check("no Horizon-days -> unspecified, scored at asof", e["horizon"] == "unspecified"
          and e["score_date"] == "2027-02-19", str(e.get("score_date")))  # asof 02-20 is a Saturday
    check("default benchmark flagged", e["benchmark"] == "SPY" and e.get("benchmark_default") is True
          and "excess_move_pct" in e)
    b0, b1 = float(spy[pd.Timestamp("2026-11-02")]), float(spy[pd.Timestamp("2027-02-19")])
    check("excess = abs move - benchmark move", abs(e["excess_move_pct"] - (e["pct_move_since_ref"] - (b1 / b0 - 1) * 100)) < 0.02,
          f"{e['excess_move_pct']} {e['pct_move_since_ref']} {e['benchmark_move_pct']}")
    check("right on abs move + right_excess present", e["call"] == "right" and e["right_excess"] is True)
    e = score(parsed("DEC-20261102-100003", "2026-11-02", **base, v2=["- Benchmark: QQQ", "- Horizon-days: 20"]))
    check("explicit benchmark, flat -> excess == abs", e["benchmark"] == "QQQ" and "benchmark_default" not in e
          and e["benchmark_move_pct"] == 0.0 and e["excess_move_pct"] == e["pct_move_since_ref"])
    # right abs but wrong vs benchmark
    table["BIG"] = series("2026-10-30", "2027-02-26", lambda i, d: 1000.0 * (1.02 ** i))
    e = score(parsed("DEC-20261102-100004", "2026-11-02", ticker="AAA", ref="100.00 USD", stance="BUY",
                     v2=["- Benchmark: BIG", "- Horizon-days: 20"]))
    check("right abs but excess negative -> right_excess False", e["call"] == "right" and e["right_excess"] is False,
          str((e["call"], e.get("excess_move_pct"))))

    e = score(parsed("DEC-20261102-100005", "2026-11-02", ticker="ENR.DE", ref="$130.00 USD", stance="BUY"))
    check("currency mismatch (USD ref on EUR line) skipped", e["scoring"] == "skipped" and "currency mismatch" in e["gap"], str(e))
    e = score(parsed("DEC-20261102-100006", "2026-11-02", ticker="RR.L", ref="£12.50", stance="BUY"))
    check("pound ref on pence-quoted .L skipped", e["scoring"] == "skipped" and "currency mismatch" in e["gap"], str(e))
    e = score(parsed("DEC-20261102-100007", "2026-11-02", ticker="RR.L", ref="101.0 GBp", stance="BUY"))
    check("GBp ref on .L scored", e["scoring"] == "scored", str(e.get("gap")))
    e = score(parsed("DEC-20261102-100008", "2026-11-02", ticker="ENR.DE", ref="100.0 EUR", stance="BUY"))
    check("matching EUR scored", e["scoring"] == "scored")
    e = score(parsed("DEC-20261102-100009", "2026-11-02", ticker="AAA", ref="150.00 USD", stance="BUY"))
    check("ref vs entry-date close >5% flagged (not skipped)", e["scoring"] == "scored" and "ref_price_flag" in e, str(e.get("ref_price_flag")))
    e = score(parsed("DEC-20261102-100010", "2026-11-02", **base))
    check("ref within 5% not flagged", "ref_price_flag" not in e)
    e = score(parsed("DEC-20261102-100011", "2026-11-02", ticker="NOPE", ref="1 USD", stance="BUY"))
    check("no price data -> gap", e["scoring"] == "skipped" and "no price data" in e["gap"])

    # outcome_state
    k = score(parsed("DEC-20261102-100012", "2026-11-02", **base, outcome="killed: stop fired"))
    s_ = score(parsed("DEC-20261102-100013", "2026-11-02", **base, outcome="superseded by DEC-20261105-100000 x"))
    o = score(parsed("DEC-20261102-100014", "2026-11-02", **base))
    check("outcome_state parsed", k["outcome_state"] == "killed" and s_["outcome_state"] == "superseded"
          and "outcome_state" not in o)
    agg = ds.aggregate([k, s_, o], "2027-02-20")
    check("outcome_state excluded from open hit rate, own bucket",
          agg["scored"] == 1 and agg["by_stance"]["BUY"]["n"] == 1
          and agg["by_outcome_state"] == {"killed": {"n": 1, "ids": [k["id"]]},
                                          "superseded": {"n": 1, "ids": [s_["id"]]}}, str(agg["by_outcome_state"]))
    check("n<10 guard on by_stance + overall", agg["by_stance"]["BUY"]["hit_rate"] is None
          and agg["by_stance"]["BUY"]["note"] == "n<10" and agg["by_stance"]["BUY"]["hit_rate_raw"] == 1.0
          and agg["hit_rate_overall"] is None and agg["hit_rate_overall_note"] == "n<10"
          and agg["hit_rate_overall_n"] == 1)


def fake_scored(i, stance, pct, seats, run_mode, state=None):
    e = {"id": f"DEC-20261102-{i:06d}", "tickers": "T", "scoring": "scored", "stance": stance, "call": "right",
         "pct_move_since_ref": pct, "review_by": "2027-12-31", "outcome": "open",
         "v2": {"seats": seats, "run_mode": run_mode}}
    if state:
        e["outcome_state"] = state
    return e


def test_by_seat_and_guard():
    up, down = 10.0, -10.0
    ents = [fake_scored(1, "BUY", up, {"fundamental": ("LONG", 6.0), "forensic-bear": ("AVOID", 7.0),
                                       "macro": ("NEUTRAL", 5.0), "x": ("NO_EDGE", 1.0)}, "committee"),
            fake_scored(2, "BUY", down, {"fundamental": ("LONG", 8.0), "forensic-bear": ("AVOID", 5.0)}, "committee"),
            fake_scored(3, "BUY", up, {"fundamental": ("LONG", 9.0)}, "simulated"),
            fake_scored(4, "BUY", up, {"fundamental": ("LONG", 9.0)}, "none"),
            fake_scored(5, "BUY", up, {"fundamental": ("LONG", 9.0)}, "committee", state="killed")]
    bs = ds.aggregate(ents, "2027-02-20")["by_seat"]
    f, b = bs["fundamental"], bs["forensic-bear"]
    check("by_seat excludes simulated/none/outcome_state, scores direction",
          f["n"] == 2 and f["hits"] == 1 and f["mean_conviction_when_right"] == 6.0
          and f["mean_conviction_when_wrong"] == 8.0, str(f))
    check("by_seat AVOID right if down", b["n"] == 2 and b["hits"] == 1 and b["mean_conviction_when_right"] == 5.0
          and b["mean_conviction_when_wrong"] == 7.0, str(b))
    check("by_seat NEUTRAL/NO_EDGE not scored", "macro" not in bs and "x" not in bs)
    check("by_seat n<10 -> null rate + note", f["hit_rate"] is None and f["note"] == "n<10" and f["hit_rate_raw"] == 0.5)
    agg = ds.aggregate(ents, "2027-02-20")
    check("simulated entries counted as excluded", agg["by_seat_simulated_excluded"] == 1)
    many = [fake_scored(i, "BUY", up, {"fundamental": ("LONG", 6.0)}, "committee") for i in range(10, 20)]
    agg = ds.aggregate(many, "2027-02-20")
    check("n>=10 reports rate", agg["by_seat"]["fundamental"]["hit_rate"] == 1.0
          and "note" not in agg["by_seat"]["fundamental"] and agg["by_stance"]["BUY"]["hit_rate"] == 1.0
          and agg["hit_rate_overall"] == 1.0 and "hit_rate_overall_note" not in agg)


# --------------------------------------------------------------------------- G-10 forecasts
def test_forecasts():
    # grammar: both kinds
    p = ds.parse_machine_v2(["- Forecast: F1 | P 0.65 | by 2027-02-20 | excess > 0",
                             "- Forecast: F2 | P=0.3 | by 2027-02-20 | Q4 FY27 data-centre revenue >= 40bn USD at the Feb print",
                             "- Forecast: F3 | P 0.5 | by 2027-02-20 | excess < 0"])
    f = {x["id"]: x for x in p["forecasts"]}
    check("Forecast parses: excess > 0", not p["errors"] and f["F1"]["kind"] == "excess" and f["F1"]["op"] == ">"
          and f["F1"]["p"] == 0.65 and f["F1"]["by"] == "2027-02-20", str(p))
    check("Forecast parses: event, P=0.3", f["F2"]["kind"] == "event" and f["F2"]["op"] is None and f["F2"]["p"] == 0.3)
    check("Forecast parses: excess < 0", f["F3"]["kind"] == "excess" and f["F3"]["op"] == "<")
    check("Forecast is a v2 line", ds.parse_machine_v2(["- Forecast: F1 | P 0.5 | by 2027-02-20 | excess > 0"])["present"])
    for bad in ("F1 | P 1.2 | by 2027-02-20 | excess > 0", "F1 | P 0.5 | by 2027-02-30 | excess > 0",
                "F1 | P 0.5 | by 20 Feb 2027 | excess > 0", "G1 | P 0.5 | by 2027-02-20 | excess > 0",
                "F1 | 0.5 | by 2027-02-20 | excess > 0", "F1 | P 0.5 | by 2027-02-20", "F1 | P 0.5 | by 2027-02-20 | ",
                "F1 | P <0-1> | by <YYYY-MM-DD, within 365d> | <excess > 0 | KPI at the next print>"):
        pb = ds.parse_machine_v2([f"- Forecast: {bad}"])
        check(f"Forecast refuses {bad[:40]!r}", len(pb["errors"]) == 1 and not pb["forecasts"], str(pb["errors"]))
    pd_ = ds.parse_machine_v2(["- Forecast: F1 | P 0.5 | by 2027-02-20 | excess > 0",
                               "- Forecast: F1 | P 0.6 | by 2027-02-20 | excess < 0"])
    check("duplicate Forecast id is an error", any("duplicate Forecast id" in e for e in pd_["errors"]))
    pr = ds.parse_machine_v2(["- Forecast-result: F2 | yes | 2027-02-21 | revenue 41bn",
                              "- Forecast-result: F3 | no | 2027-02-22"])
    check("Forecast-result parses (note optional) and is not a v2 line", not pr["errors"] and not pr["present"]
          and pr["forecast_results"] == {"F2": {"hit": True, "date": "2027-02-21", "note": "revenue 41bn"},
                                         "F3": {"hit": False, "date": "2027-02-22", "note": ""}}, str(pr))
    for bad in ("F2 | maybe | 2027-02-21", "F2 | yes | 21/02/2027", "F2 | yes", "x | yes | 2027-02-21"):
        pb = ds.parse_machine_v2([f"- Forecast-result: {bad}"])
        check(f"Forecast-result refuses {bad!r}", len(pb["errors"]) == 1 and not pb["forecast_results"])

    tmp = tempfile.mkdtemp()
    try:
        def verdict(dec_id, date, **kw):
            d = os.path.join(tmp, "c" + dec_id + str(len(os.listdir(tmp))))
            write(d, dec_id, entry_text(dec_id, date, **kw))
            return dl.check_dir(d, None)

        base = ["- Horizon-days: 180", "- Benchmark: SPY", "- Kill: ENR.DE weekly-close < 95 EUR", "- P-thesis: 0.5",
                "- Run-mode: committee", "- Model: claude-opus-5-5", "- Prompt-SHA: 73f44aea3d33",
                "- Edge: analytical", "- Source: user-prompt"]
        post, pre = "DEC-20261119-100000", "DEC-20261117-100000"
        ev = "- Forecast: F1 | P 0.6 | by 2027-02-12 | KPI at the next print"
        ex = "- Forecast: F2 | P 0.7 | by 2027-02-17 | excess > 0"
        kw = dict(stance="BUY 2%")
        n, e = verdict(post, "2026-11-19", v2=base + [ev, ex], **kw)
        check("forecasts: one event + one excess pass check", not e, str(e))
        n, e = verdict(post, "2026-11-19", v2=base, **kw)
        check("post-cutoff P-thesis entry without Forecast fails", any("needs 1 to 3" in x for x in e), str(e))
        n, e = verdict(pre, "2026-11-17", v2=[x for x in base if "Model" not in x and "Prompt" not in x
                                              and "Edge" not in x and "Source" not in x], **kw)
        check("pre-cutoff entry without forecasts passes", not e, str(e))
        n, e = verdict(post, "2026-11-19", typ="theme", ticker="BOOK", ref="NAV 1", stance="WATCH")
        check("post-cutoff theme entry needs no Forecast", not any("Forecast" in x for x in e), str(e))
        four = [f"- Forecast: F{i} | P 0.5 | by 2027-02-12 | KPI {i}" for i in range(1, 5)]
        n, e = verdict(post, "2026-11-19", v2=base + four, **kw)
        check("more than 3 Forecast lines fails", any("at most 3" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + [ev, ev.replace("0.6", "0.7")], **kw)
        check("duplicate Forecast id fails", any("duplicate Forecast id" in x for x in e), str(e))
        for by, why in (("2026-11-19", "on the entry date"), ("2026-11-10", "before the entry date"),
                        ("2027-11-20", "366 days out")):
            n, e = verdict(post, "2026-11-19", v2=base + [ev.replace("2027-02-12", by)], **kw)
            check(f"Forecast by {why} fails", any("must be after the entry date" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + [ev.replace("2027-02-12", "2027-11-19")], **kw)
        check("Forecast by exactly 365 days out passes", not e, str(e))
        nb = [x for x in base if "Benchmark" not in x]
        n, e = verdict(post, "2026-11-19", v2=nb + [ex], **kw)
        check("excess forecast without a Benchmark line fails",
              any("needs exactly one non-BOOK ticker and a Benchmark" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + [ex], ticker="ENR.DE, NVDA", **kw)
        check("excess forecast on several tickers fails", any("needs exactly one non-BOOK ticker" in x for x in e), str(e))
        n, e = verdict(post, "2026-11-19", v2=base + [ev], ticker="ENR.DE, NVDA", **kw)
        check("event forecast on several tickers is fine", not e, str(e))
        res = "- Forecast-result: F1 | yes | 2027-02-13 | beat"
        t = entry_text(post, "2026-11-19", v2=base + [ev, ex], **kw).replace("- Link:", res + "\n- Link:")
        d = os.path.join(tmp, "res_ok")
        write(d, post, t)
        n, e = dl.check_dir(d, None)
        check("result on an event forecast, between Outcome and Link, passes", not e, str(e))
        for label, line, frag in (("on an excess forecast", "- Forecast-result: F2 | yes | 2027-02-18", "excess"),
                                  ("for an unknown id", "- Forecast-result: F9 | yes | 2027-02-18", "names no Forecast"),
                                  ("dated before the entry", "- Forecast-result: F1 | yes | 2026-11-18", "before the entry date"),
                                  ("malformed", "- Forecast-result: F1 | maybe | 2027-02-18", "yes or no")):
            d = os.path.join(tmp, "res_" + label.replace(" ", "_"))
            write(d, post, entry_text(post, "2026-11-19", v2=base + [ev, ex], **kw).replace("- Link:", line + "\n- Link:"))
            n, e = dl.check_dir(d, None)
            check(f"Forecast-result {label} fails", any(frag in x for x in e), str(e))
        d = os.path.join(tmp, "res_dup")
        write(d, post, entry_text(post, "2026-11-19", v2=base + [ev, ex], **kw).replace(
            "- Link:", res + "\n" + res + "\n- Link:"))
        n, e = dl.check_dir(d, None)
        check("two results for one id fail", any("duplicate Forecast-result" in x for x in e), str(e))

        # decision_log new --forecast
        ddir = os.path.join(tmp, "new")
        r = run_new(ddir, "2026-11-19T10:00:00", "--forecast", "F1 | P 0.6 | by 2027-02-12 | excess > 0",
                    "--forecast", "F2 | P 0.4 | by 2027-02-12 | KPI at the print")
        t = open(os.path.join(ddir, "DEC-20261119-100000.md"), encoding="utf-8").read() if r.returncode == 0 else ""
        check("new --forecast (repeatable) writes the lines after Source, no placeholder",
              r.returncode == 0 and "- Forecast: F1 | P 0.6 | by 2027-02-12 | excess > 0\n"
              "- Forecast: F2 | P 0.4 | by 2027-02-12 | KPI at the print\n" in t and "P <0-1>" not in t.split("- Source:")[1].split("- Decision:")[0],
              r.stderr[-300:])
        before = set(os.listdir(ddir))
        for bad in (["--forecast", "F1 | P 7 | by 2027-02-12 | excess > 0"],
                    ["--forecast", "F1 | P 0.5 | by 2027-02-12 | a", "--forecast", "F1 | P 0.5 | by 2027-02-12 | b"],
                    sum((["--forecast", f"F{i} | P 0.5 | by 2027-02-12 | k"] for i in range(1, 5)), [])):
            r = run_new(ddir, "2026-11-19T10:05:00", *bad)
            check(f"new --forecast refuses {bad[1][:30]!r}", r.returncode != 0 and set(os.listdir(ddir)) == before,
                  r.stdout[-200:] + r.stderr[-200:])

        # decision_review resolve
        did = "DEC-20261119-110000"
        body = base + [ev, ex]
        for eol in ("\r\n", "\n"):
            d = os.path.join(tmp, "rs" + str(len(eol)))
            write(d, did, entry_text(did, "2026-11-19", v2=body, eol=eol, **kw))
            p = os.path.join(d, did + ".md")
            old = open(p, "rb").read()
            res = dr.resolve_forecast(d, did, "F1", "yes", "2027-02-13", "beat the print")
            new = open(p, "rb").read()
            exp = old.replace(b"- Outcome: open", b"- Outcome: open" + eol.encode()
                              + b"- Forecast-result: F1 | yes | 2027-02-13 | beat the print")
            lbl = "CRLF" if eol == "\r\n" else "LF"
            check(f"resolve inserts after Outcome, bytes elsewhere untouched ({lbl})",
                  new == exp and res["old"] is None, str(new[-200:]))
            n, e = dl.check_dir(d, None)
            check(f"resolved entry passes check ({lbl})", not [x for x in e if "Forecast" in x], str(e))
            dr.resolve_forecast(d, did, "F1", "no", "2027-02-14")
            new2 = open(p, "rb").read()
            check(f"resolve replaces the same id's line ({lbl})",
                  new2 == old.replace(b"- Outcome: open", b"- Outcome: open" + eol.encode()
                                      + b"- Forecast-result: F1 | no | 2027-02-14") and new2.count(b"Forecast-result") == 1)
        d = os.path.join(tmp, "rs_refuse")
        write(d, did, entry_text(did, "2026-11-19", v2=body, **kw))
        p = os.path.join(d, did + ".md")
        before = open(p, "rb").read()
        for label, args, exc, frag in (("an excess forecast", (did, "F2", "yes", "2027-02-18"), ValueError, "excess"),
                                       ("an unknown id", (did, "F9", "yes", "2027-02-18"), ValueError, "no Forecast F9"),
                                       ("a legacy id", ("DEC-054", "F1", "yes", "2027-02-18"), ValueError, "legacy"),
                                       ("a missing entry", ("DEC-20261119-999999", "F1", "yes", "2027-02-18"),
                                        FileNotFoundError, "no such entry"),
                                       ("a date before the entry", (did, "F1", "yes", "2026-11-18"), ValueError, "before the entry"),
                                       ("a bad answer", (did, "F1", "maybe", "2027-02-18"), ValueError, "yes or no")):
            try:
                dr.resolve_forecast(d, *args)
                ok = False
            except exc as err:
                ok = frag in str(err)
            check(f"resolve refuses {label}", ok)
        check("refused resolves leave the file untouched", open(p, "rb").read() == before)
        did0 = "DEC-20250101-110000"   # dated long ago, so "today" is never before the entry date
        write(d, did0, entry_text(did0, "2025-01-01", v2=[x.replace("2027-02-12", "2025-06-01") for x in body], **kw))
        dr.resolve_forecast(d, did0, "F1", "yes")
        check("resolve defaults the date to today",
              f"| yes | {datetime.date.today().isoformat()}" in open(os.path.join(d, did0 + ".md"), encoding="utf-8").read())

        # digest: forecasts_due / forecasts_upcoming (event forecasts without a result, any entry state)
        dd = os.path.join(tmp, "dig")
        ev_due = "- Forecast: F1 | P 0.6 | by 2026-12-10 | KPI at the Dec print"
        ev_soon = "- Forecast: F2 | P 0.6 | by 2026-12-18 | KPI at the Dec 18 print"
        ev_far = "- Forecast: F3 | P 0.6 | by 2027-03-01 | KPI later"
        write(dd, "DEC-20261119-120000", entry_text("DEC-20261119-120000", "2026-11-19",
              v2=base + [ev_due, ev_soon, ev_far, "- Forecast: F4 | P 0.6 | by 2026-12-10 | excess > 0"], **kw))
        write(dd, "DEC-20261119-120100", entry_text("DEC-20261119-120100", "2026-11-19", outcome="closed-right",
              v2=base + ["- Forecast: F1 | P 0.6 | by 2026-12-05 | KPI done"], **kw).replace(
                  "- Link:", "- Forecast-result: F1 | yes | 2026-12-06\n- Link:"))
        d = dr.digest(dd, "2026-12-15", closes_fn=lambda tk, s: None)
        due, up = d["forecasts_due"], d["forecasts_upcoming"]
        check("digest: event forecast past `by` with no result is due; excess and resolved are not",
              [(x["id"], x["forecast"]) for x in due] == [("DEC-20261119-120000", "F1")] and due[0]["days_since"] == 5
              and due[0]["new"] and due[0]["observable"] == "KPI at the Dec print", str(due))
        check("digest: forecast within DUE_DAYS is upcoming, later ones are not",
              [(x["forecast"], x["days_left"]) for x in up] == [("F2", 3)], str(up))
        check("digest: forecasts_due is an action item and counted",
              d["counts"]["forecasts_due"] == 1 and d["counts"]["forecasts_upcoming"] == 1 and d["actionable"] >= 1)
        md = dr.render_digest_md(d)
        check("digest markdown lists forecasts due and upcoming", "## Forecasts due" in md and "## Forecasts coming up" in md
              and "forecasts due 1" in md)
        d2 = dr.digest(dd, "2026-12-15", closes_fn=lambda tk, s: None, since="2026-12-12")
        check("digest: forecasts_due `new` follows since (by before since)", d2["forecasts_due"][0]["new"] is False)
        dr.resolve_forecast(dd, "DEC-20261119-120000", "F1", "no", "2026-12-11")
        d3 = dr.digest(dd, "2026-12-15", closes_fn=lambda tk, s: None)
        check("digest: a resolved forecast drops out of forecasts_due", d3["forecasts_due"] == [])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_compat():
    check("thesis_summary names still importable", all(hasattr(ds, n) for n in (
        "_INFO", "_LONGISH", "_SHORTISH", "parse_log", "parse_ref_price", "stance_token", "DEC_ID_RE",
        "score_entry", "aggregate", "_parse_lines")))
    check("parse_ref_price legacy forms", ds.parse_ref_price("1399p GBX") == (1399.0, "GBX")
          and ds.parse_ref_price("$215.62 USD (~$216)") == (215.62, "USD")
          and ds.parse_ref_price("197.6 GBp") == (197.6, "GBX")
          and ds.parse_ref_price("161.28 JPY per USD") == (161.28, "JPY")
          and ds.parse_ref_price("$1,769 USD / €1,548") == (1769.0, "USD"))
    e = ds._parse_lines(entry_text("DEC-20261113-100000", "2026-11-13", v2=["- Run-mode: committee"]).splitlines())[0]
    check("parse_log attaches v2 only when present", e["v2"]["run_mode"] == "committee"
          and "v2" not in ds._parse_lines(entry_text("DEC-20261113-100001", "2026-11-13").splitlines())[0])


def test_exempt():
    """config/decision_check_exempt.json: merged-but-frozen entries' errors are waived, not dropped silently,
    and an exemption whose entry is clean is itself an error."""
    tmp = tempfile.mkdtemp()
    try:
        post = "DEC-20261113-090000"
        write(tmp, post, entry_text(post, "2026-11-13", v2=[]))
        n, e = dl.check_dir(tmp, None, exempt={})
        check("exempt: broken entry fails without an exemption", bool(e), str(e))
        waived = []
        n, e = dl.check_dir(tmp, None, exempt={post: "frozen"}, waived=waived)
        check("exempt: listed entry's errors are waived", not e and waived and all(w.startswith(post) for w in waived),
              f"{e} {waived}")
        other = "DEC-20261113-100000"
        write(tmp, other, entry_text(other, "2026-11-13", v2=[]))
        n, e = dl.check_dir(tmp, None, exempt={post: "frozen"})
        check("exempt: an unlisted entry still fails", any(x.startswith(other) for x in e), str(e))
        clean = os.path.join(tmp, "clean")
        os.makedirs(clean)
        write(clean, "DEC-20261101-090000", entry_text("DEC-20261101-090000", "2026-11-01", v2=[]))
        n, e = dl.check_dir(clean, None, exempt={"DEC-20261101-090000": "fixed"})
        check("exempt: stale exemption is an error", any("has no errors" in x for x in e), str(e))
        n, e = dl.check_dir(clean, None, exempt={"DEC-20990101-000000": "absent"})
        check("exempt: absent id is ignored", not e, str(e))
        real = dl.load_exempt()
        check("exempt: config lists only DEC ids with reasons",
              all(dl._NEW_ID.match(k) and isinstance(v, str) and v.strip() for k, v in real.items()), str(real))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_parse_v2()
    test_new_and_from_run()
    test_attributable()
    test_check_rules()
    test_real_decisions()
    test_exempt()
    test_weekly_and_eval()
    test_sweep()
    test_close()
    test_watcher_window_and_after()
    test_watcher_plan_cancel_unchecked_since()
    test_lapsed_duplicate_ids()
    test_semantic_check()
    test_scoring()
    test_by_seat_and_guard()
    test_forecasts()
    test_compat()
    print(f"\n{len(FAILURES)} failure(s): {FAILURES}" if FAILURES else "\nall decision tests passed")
    sys.exit(1 if FAILURES else 0)
