#!/usr/bin/env python3
"""In-loop gates (WP8): lint_report parity, the SubagentStop lint gate, the round-1 read guard.
Offline; synthetic hook inputs and temp folders, plus read-only lint of committed runs."""
import glob
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "scripts", "hooks"))
import run_trace  # noqa: E402
import seat_read_guard as guard  # noqa: E402
import seat_stop_lint as gate  # noqa: E402
import spawn  # noqa: E402
import verdicts  # noqa: E402

FAILURES = []
RUN = "2026-12-11-TEST"


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def verdict(stem, **kw):
    v = {"schema": 2, "seat": stem, "round": 1, "stance": "NEUTRAL", "conviction": 3, "summary": "No edge yet.",
         "p_thesis": None, "fair_value": None, "evidence": ["price 30.41 (data_pack.json)"]}
    v.update(kw)
    return "Analysis.\n\n## VERDICT\n```json\n" + json.dumps(v) + "\n```\n"


def make_run(base, request_type="single-equity"):
    rd = os.path.join(base, "theses", RUN)
    os.makedirs(os.path.join(rd, "reports"))
    man = {"schema": 2, "run_id": RUN, "request_type": request_type, "mode": "committee",
           "roster": {"voting": ["buy-side", "forensic-bear"], "overlays": ["cro"], "redteam": [],
                      "core": ["buy-side", "forensic-bear"]}}
    with open(os.path.join(rd, "run_manifest.json"), "w") as fh:
        json.dump(man, fh)
    return rd


def test_lint_report_parity():
    runs = []
    for d in sorted(glob.glob(os.path.join(ROOT, "theses", "*")), reverse=True):
        r = verdicts.lint_run(d)
        if r.get("seats"):
            runs.append((d, r))
        if len(runs) == 3:
            break
    committed = [d for d in glob.glob(os.path.join(ROOT, "theses", "*")) if os.path.basename(d) != "NVDA-smoketest"]
    if not committed:
        print("skip  parity: committed runs  (theses/ runs not present in this checkout)")
    else:
        check("parity: three committed runs with seats found", len(runs) == 3, str(len(runs)))
        for d, r in runs:
            iso = {x["message"] for x in r.get("error_details", []) if x["kind"] == "round1_isolation"}
            for stem, st in r["seats"].items():
                lr = verdicts.lint_report(d, stem)
                same = lr["status"] == st["status"] and (st["status"] == "missing" or lr["errors"] == st["errors"])
                same = same and set(lr["isolation"]) == {m for m in iso if m.startswith(f"round-1 isolation: {stem} ")}
                check(f"parity: {os.path.basename(d)} {stem}", same, f"{st} vs {lr}")
    tmp = tempfile.mkdtemp()
    try:
        rd = make_run(tmp)
        with open(os.path.join(rd, "reports", "buy-side.md"), "w") as fh:
            fh.write(verdict("buy-side", fair_value=40.0))
        lr = verdicts.lint_report(rd, "buy-side", strict=True)
        check("lint_report: strict voting seat with a fair value and no fv_method is invalid",
              lr["status"] == "invalid" and any("fv_method" in e for e in lr["errors"]), str(lr))
        with open(os.path.join(rd, "reports", "forensic-bear.md"), "w") as fh:
            fh.write("I read HOUSE_VIEW.md first.\n" + verdict("forensic-bear"))
        lr = verdicts.lint_report(rd, "forensic-bear", strict=True)
        check("lint_report: an isolation hit is reported apart, not as a fixable error",
              lr["status"] == "ok" and lr["isolation"] and not lr["errors"], str(lr))
        check("lint_report: a missing report", verdicts.lint_report(rd, "cro")["status"] == "missing")
    finally:
        shutil.rmtree(tmp)


def _transcript(base, prompt, agent_id="a1"):
    p = os.path.join(base, f"agent-{agent_id}.jsonl")
    with open(p, "w") as fh:
        fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
    return p


def test_stop_gate():
    tmp = tempfile.mkdtemp()
    try:
        rd = make_run(tmp)
        rp = os.path.join(rd, "reports", "buy-side.md")
        tp = _transcript(tmp, f"Round 1, seat `buy-side`.\n\nREPORT_PATH: {rp}\n")
        pl = {"agent_type": "buy-side", "agent_id": "a1", "agent_transcript_path": tp, "cwd": tmp}
        seats = {"buy-side", "cro"}
        b1, r1, _ = gate.decide(pl, seats)
        b2, _, _ = gate.decide(pl, seats)
        b3, r3, rec = gate.decide(pl, seats)
        check("gate: a missing report is sent back twice, then the stop is allowed",
              b1 and b2 and not b3 and r3 is None and rec["blocks"] == 2 and rec["final"] == "missing", str(rec))
        check("gate: the reason names the report path and the check count",
              "no report at" in r1.lower() and "stop check 1 of 2" in r1, r1)
        with open(rp, "w") as fh:
            fh.write("Analysis.\n\n## VERDICT\n```json\n{\"seat\": \"buy-side\", \"round\": 3}\n```\n")
        tp2 = _transcript(tmp, f"Round 1.\nREPORT_PATH: {rp}\n", "a2")
        pl2 = dict(pl, agent_id="a2", agent_transcript_path=tp2)
        b, reason, _ = gate.decide(pl2, seats)
        check("gate: a broken VERDICT block blocks with the lint errors", b and "round" in reason, str(reason))
        with open(rp, "w") as fh:
            fh.write(verdict("buy-side"))
        b, reason, rec = gate.decide(pl2, seats)
        check("gate: the fixed report passes and the record says so",
              not b and rec["final"] == "ok" and rec["blocks"] == 1 and len(rec["checks"]) == 2, str(rec))
        row = run_trace.attach_gate({"agent_id": "a2"}, rd)
        check("trace: the gate record is copied into the seat's trace row",
              row.get("gate", {}).get("blocks") == 1 and row["gate"]["final"] == "ok", str(row))
        summ = run_trace.summarise([dict(row, role="seat", seat="buy-side"),
                                    dict(run_trace.attach_gate({"agent_id": "a1"}, rd), role="seat", seat="x")])
        check("trace: the summary counts gate blocks and failed seats",
              summ["gate_blocks"] == 3 and summ["gate_failed"] == ["x"], str(summ))
        check("gate: non-committee subagents are not checked",
              gate.decide(dict(pl, agent_type="general-purpose"), seats) == (False, None, None))
        tp3 = _transcript(tmp, "Explore the repo.", "a3")
        check("gate: a prompt with no REPORT_PATH is not checked",
              gate.decide(dict(pl, agent_id="a3", agent_transcript_path=tp3), seats) == (False, None, None))
        rel = gate.report_path(f"REPORT_PATH: theses/{RUN}/reports/buy-side.md", tmp)
        check("gate: a relative REPORT_PATH resolves against the subagent cwd", rel == rp, rel)
    finally:
        shutil.rmtree(tmp)


SEATS = {"buy-side", "forensic-bear", "cro", "wrapper-tax", "trade-historian", "redteam-bear",
         "quant-researcher-r2", "cro-postdraft"}
OVERLAYS = {"cro", "wrapper-tax", "trade-historian"}
R1 = f"Round 1, seat `forensic-bear`.\n\nRun folder: theses/{RUN}\n"


def blocked(tool, inp, seat="forensic-bear", prompt=R1, cwd=None):
    pl = {"agent_type": seat, "agent_id": "x", "tool_name": tool, "tool_input": inp, "cwd": cwd or ROOT}
    return guard.decide(pl, SEATS, OVERLAYS, prompt=prompt)[0]


def test_read_guard():
    run = f"theses/{RUN}"
    other = "theses/2026-11-01-TEST"
    check("guard: the main session is not checked",
          not guard.decide({"tool_name": "Read", "tool_input": {"file_path": f"{run}/HOUSE_VIEW.md"}},
                           SEATS, OVERLAYS, prompt="")[0])
    cases = [
        ("Read", {"file_path": f"{run}/HOUSE_VIEW.md"}, True, "house view"),
        ("Read", {"file_path": f"{run}/DRAFT_CONSENSUS.md"}, True, "draft"),
        ("Read", {"file_path": f"{run}/THESIS.md"}, True, "memo"),
        ("Read", {"file_path": f"{run}/portfolio_context.json"}, True, "book file"),
        ("Read", {"file_path": f"{run}/prior_context.json"}, True, "prior context"),
        ("Read", {"file_path": f"{run}/trade_stats-2026.json"}, True, "trade stats"),
        ("Read", {"file_path": f"{run}/reports/buy-side.md"}, True, "another seat's report"),
        ("Read", {"file_path": f"{run}/reports/forensic-bear.md"}, False, "own report"),
        ("Read", {"file_path": f"{run}/data_pack.json"}, False, "pack file"),
        ("Read", {"file_path": f"{run}/SHARED_DIGEST.md"}, False, "digest"),
        ("Read", {"file_path": f"{run}/sources/filing_facts.json"}, False, "sources"),
        ("Read", {"file_path": "decisions/DEC-20261126-134555.md"}, True, "a decision entry"),
        ("Read", {"file_path": f"{other}/THESIS.md"}, True, "another run"),
        ("Read", {"file_path": f"{other}/data_pack.json"}, True, "another run's pack"),
        ("Read", {"file_path": "tools/valuation.py"}, False, "tool source"),
        ("Grep", {"pattern": "fair value", "path": run}, True, "unfiltered grep of the run folder"),
        ("Grep", {"pattern": "x", "path": f"{run}/reports"}, True, "grep of reports/"),
        ("Grep", {"pattern": "x", "path": run, "glob": "*.json"}, True, "json glob over the run folder"),
        ("Grep", {"pattern": "x", "path": run, "glob": "**/*.md"}, True, "md glob over the run folder"),
        ("Grep", {"pattern": "x", "path": run, "glob": "*.{csv,md}"}, True, "brace glob"),
        ("Grep", {"pattern": "x", "path": run, "glob": "data_pack.json"}, False, "named pack file"),
        ("Grep", {"pattern": "x", "path": f"{run}/sources"}, False, "sources folder"),
        ("Grep", {"pattern": "def ", "path": ROOT, "glob": "*.py"}, False, "repo grep over python"),
        ("Grep", {"pattern": "def ", "type": "py"}, False, "repo grep by type py"),
        ("Grep", {"pattern": "RIO", "type": "md"}, True, "repo grep by type md"),
        ("Grep", {"pattern": "RIO"}, True, "unfiltered repo grep"),
        ("Grep", {"pattern": "x", "path": "theses"}, True, "grep over every run"),
        ("Bash", {"command": f"cat {run}/HOUSE_VIEW.md"}, True, "cat the house view"),
        ("Bash", {"command": f"python3 tools/risk_sizing.py --book {run}/portfolio_context.json"}, True, "book via a tool"),
        ("Bash", {"command": f"python3 tools/valuation.py dcf {run}/data_pack.json"}, False, "tool on a pack file"),
        ("Bash", {"command": f"grep -n margin {run}/data_pack.json"}, False, "grep one pack file"),
        ("Bash", {"command": "grep -rn RIO theses/"}, True, "recursive grep of theses"),
        ("Bash", {"command": "rg -n 'fair value' ."}, True, "rg over the repo"),
        ("Bash", {"command": f"head -50 {run}/reports/buy-side.md"}, True, "another seat's report"),
        ("Bash", {"command": "ls decisions/"}, True, "decisions folder"),
        ("Bash", {"command": f"ls {other}/"}, True, "another run"),
        ("Bash", {"command": "python3 -c \"import numpy; print(numpy.__version__)\""}, False, "plain python"),
    ]
    for tool, inp, want, label in cases:
        got = blocked(tool, inp)
        check(f"guard: {label} -> {'deny' if want else 'allow'}", got == want, f"{tool} {inp}")
    check("guard: the house view is fine for an overlay", not blocked("Read", {"file_path": f"{run}/HOUSE_VIEW.md"}, seat="cro"))
    check("guard: and for a round-2 agent", not blocked("Read", {"file_path": f"{run}/HOUSE_VIEW.md"}, seat="redteam-bear"))
    check("guard: a voting agent type on a round-2 prompt is left alone",
          not blocked("Read", {"file_path": f"{run}/HOUSE_VIEW.md"}, prompt=f"Round 2, seat `forensic-bear`.\n{run}"))
    check("guard: with its own run unknown, another run's pack is not judged",
          not blocked("Read", {"file_path": f"{other}/data_pack.json"}, prompt="Round 1."))
    tmp = tempfile.mkdtemp()
    try:
        make_run(tmp, "portfolio-action")
        book = f"theses/{RUN}/portfolio_context.json"
        check("guard: on a portfolio-action run the book is readable",
              not blocked("Read", {"file_path": book}, cwd=tmp))
        check("guard: but the house view is not",
              blocked("Read", {"file_path": f"theses/{RUN}/HOUSE_VIEW.md"}, cwd=tmp))
        sess = os.path.join(tmp, "sess")
        os.makedirs(os.path.join(sess, "subagents"))
        _transcript(os.path.join(sess, "subagents"), R1, "abc")
        got = guard.subagent_prompt({"transcript_path": sess + ".jsonl", "agent_id": "abc"})
        check("guard: the spawn prompt is read from the subagent transcript", got.startswith("Round 1"), got)
    finally:
        shutil.rmtree(tmp)
    check("guard: its file lists cover tools/spawn.py's round-1 exclusions",
          set(spawn.NEVER_ROUND1) - {"run_manifest.json", "pack_manifest.json"} <= set(guard.NEVER_ROUND1)
          and set(spawn.BOOK_FILES) == set(guard.BOOK_FILES))
    check("guard: overlays come from config/roster.json",
          guard.overlays() == set(json.load(open(os.path.join(ROOT, "config", "roster.json")))["overlays"]))


def test_settings():
    with open(os.path.join(ROOT, ".claude", "settings.json")) as fh:
        hooks = json.load(fh)["hooks"]
    pre = {h["matcher"]: h["hooks"][0] for h in hooks["PreToolUse"]}
    rd = pre.get("Read|Grep|Bash") or {}
    check("settings: the read guard is wired for Read, Grep and Bash and fails closed",
          "seat_read_guard.py" in rd.get("command", "") and rd.get("onFailure") == "block", str(rd))
    stop = [h for g in hooks["SubagentStop"] for h in g["hooks"]]
    lint = [h for h in stop if "seat_stop_lint.py" in h["command"]]
    check("settings: the stop gate is wired on SubagentStop and fails open",
          len(lint) == 1 and "onFailure" not in lint[0], str(lint))


if __name__ == "__main__":
    test_lint_report_parity()
    test_stop_gate()
    test_read_guard()
    test_settings()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
