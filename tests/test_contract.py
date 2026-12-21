"""Offline tests for scripts/contract_check.py (PR contract) and scripts/merge_pr.py (merge rule).

Pure inputs for the rules; throwaway git repos (no bash, no network) for the git layer.
Run: python tests/test_contract.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import contract_check as cc  # noqa: E402
import merge_pr as mp  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"{'ok  ' if cond else 'FAIL'}  {name}" + ("" if cond else f"  {detail}"))
    if not cond:
        FAILURES.append(name)


DEC = ("### DEC-20261113-000000\n- Ticker(s): NVDA\n- Stance: WAIT\n- Rationale: base case\n"
       "- Outcome: open\n- Link: theses/x\n")


def forecasts(changes, base, head):
    return cc.check_forecasts(changes, lambda p: base.get(p), lambda p: head.get(p))


# --- (a) forecasts immutable -----------------------------------------------------------------
P = "decisions/DEC-20261113-000000.md"
check("a: added decision ok", forecasts([("A", P)], {}, {P: DEC}) == [])
check("a: outcome-only edit ok",
      forecasts([("M", P)], {P: DEC}, {P: DEC.replace("Outcome: open", "Outcome: HIT 2026-12-01")}) == [])
check("a: CRLF vs LF normalised",
      forecasts([("M", P)], {P: DEC}, {P: DEC.replace("\n", "\r\n")}) == [])
f = forecasts([("M", P)], {P: DEC}, {P: DEC.replace("WAIT", "BUY")})
check("a: stance edit fails with line number", len(f) == 1 and "line 3" in f[0] and "WAIT" in f[0], f)
f = forecasts([("M", P)], {P: DEC}, {P: DEC + "- Extra: x\n"})
check("a: added line fails", any("line count" in x for x in f), f)
f = forecasts([("M", P)], {P: DEC}, {P: DEC.replace("- Outcome: open\n", "")})
check("a: removed outcome line fails", bool(f), f)
f = forecasts([("D", P)], {P: DEC}, {})
check("a: delete/rename fails", len(f) == 1 and "immutable" in f[0], f)
long = DEC.replace("base case", "x" * 300)
f = forecasts([("M", P)], {P: DEC}, {P: long})
check("a: long lines truncated", len(f) == 1 and len(f[0]) < 400 and "..." in f[0], f)

LS = "decisions/LESSONS.md"
check("a: lessons append ok", forecasts([("M", LS)], {LS: "one\ntwo\n"}, {LS: "one\ntwo\nthree\n"}) == [])
check("a: lessons edit fails", bool(forecasts([("M", LS)], {LS: "one\ntwo\n"}, {LS: "one\nTWO\nthree\n"})))
check("a: lessons delete fails", bool(forecasts([("D", LS)], {LS: "one\n"}, {})))
check("a: lessons truncate fails", bool(forecasts([("M", LS)], {LS: "one\ntwo\n"}, {LS: "one\n"})))
LE = "decisions/LESSON_EVENTS.md"
check("a: lesson events append ok", forecasts([("M", LE)], {LE: "one\n"}, {LE: "one\ntwo\n"}) == [])
check("a: lesson events edit fails", bool(forecasts([("M", LE)], {LE: "one\ntwo\n"}, {LE: "one\nTWO\n"})))
check("a: lesson events delete fails", bool(forecasts([("D", LE)], {LE: "one\n"}, {})))
check("a: lesson events added ok", forecasts([("A", LE)], {}, {LE: "one\n"}) == [])

LG = "DECISION_LOG.md"
LOG = "### DEC-001\n- Outcome: open\n### DEC-002\n- Outcome: open\n"
check("a: legacy outcome edit ok",
      forecasts([("M", LG)], {LG: LOG}, {LG: LOG.replace("open", "HIT", 1)}) == [])
check("a: legacy other edit fails",
      bool(forecasts([("M", LG)], {LG: LOG}, {LG: LOG.replace("DEC-001", "DEC-009")})))
check("a: legacy line added fails", bool(forecasts([("M", LG)], {LG: LOG}, {LG: LOG + "x\n"})))
check("a: unrelated paths ignored", forecasts([("M", "tools/x.py"), ("M", "decisions/README.md")], {}, {}) == [])

# --- (b) run folders: data, not code ---------------------------------------------------------
R = "2026-11-13-NVDA"
check("b: cutoff is strictly after", not cc.strict_run("2026-11-12-NVDA") and cc.strict_run(R)
      and not cc.strict_run("USDJPY"))


def code(files, added=(), srcs=None):
    return cc.check_run_code(R, [f"theses/{R}/{x}" for x in files], lambda p: (srcs or {}).get(p),
                             [f"theses/{R}/{x}" for x in added])


check("b: data-only folder ok", code(["THESIS.md", "reports/a.md"]) == [])
check("b: stray .py fails", len(code(["_build.py"])) == 1 and "_build.py" in code(["_build.py"])[0])
S = f"theses/{R}/scratch/a.py"
check("b: good scratch ok", code(["scratch/a.py"], srcs={S: 'import sys\nsys.path.insert(0, "tools")\n'}) == [])
check("b: scratch without sys.path fails", len(code(["scratch/a.py"], srcs={S: "print(1)\n"})) == 1)
check("b: scratch with yf.download fails",
      any("yf.download" in x for x in code(["scratch/a.py"], srcs={S: 'sys.path.insert(0, "tools")\nyf.download("X")'})))
for raw in ("ibkr_raw.json", "trade_history.json", "portfolio_context_norm.json", "mcp-1.txt"):
    check(f"b: raw dump {raw} fails", len(code([raw], added=[raw])) == 1)
check("b: raw dump already at head but not added is not flagged", code(["ibkr_raw.json"]) == [])

# --- (c) lint interpretation -----------------------------------------------------------------
check("c: lint ok", cc.interpret_lint(0, {"status": "ok"}, R) == [])
check("c: lint degraded and legacy pass",
      cc.interpret_lint(0, {"status": "degraded"}, R) == [] and cc.interpret_lint(0, {"status": "legacy-skipped"}, R) == [])
f = cc.interpret_lint(0, {"status": "invalid", "seats": {"a": {"status": "invalid", "errors": ["bad stance"]}}}, R)
check("c: lint invalid fails with seat errors", len(f) == 1 and "bad stance" in f[0], f)
check("c: lint crash fails", bool(cc.interpret_lint(1, {"error": "boom"}, R)) and bool(cc.interpret_lint(1, None, R)))
check("c: provenance ok", cc.interpret_provenance(0, {"ok": True}, R) == [])
f = cc.interpret_provenance(1, {"ok": False, "unsourced": [{"value": 12.3}]}, R)
check("c: provenance fail lists unsourced", len(f) == 1 and "12.3" in f[0], f)


def fake_runner(lint, prov):
    calls = []

    def run(argv):
        calls.append(argv[0])
        return lint if "verdicts" in argv[0] else prov
    run.calls = calls
    return run


tmp = tempfile.mkdtemp()
try:
    rd = os.path.join(tmp, "run")
    os.makedirs(rd)
    rn = fake_runner((0, '{"status":"ok"}'), (0, '{"ok":true}'))
    fails, notes = cc.check_lint("r", rd, rn)
    check("c: no reports/ skips lint with note", fails == [] and rn.calls == [] and "skipped" in notes[0], (fails, notes))
    os.makedirs(os.path.join(rd, "reports"))
    fails, notes = cc.check_lint("r", rd, rn)
    check("c: lint runs, provenance skipped without THESIS", fails == [] and rn.calls == ["tools/verdicts.py"], (fails, rn.calls))
    with open(os.path.join(rd, "THESIS.md"), "w", encoding="utf-8") as fh:
        fh.write("x")
    rn = fake_runner((0, '{"status":"ok"}'), (1, '{"ok": false, "unsourced": [1]}'))
    fails, _ = cc.check_lint("r", rd, rn)
    check("c: provenance failure surfaces", len(fails) == 1 and "provenance" in fails[0], fails)
finally:
    shutil.rmtree(tmp, ignore_errors=True)


# --- git layer: throwaway repos --------------------------------------------------------------
def git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                       cwd=cwd, capture_output=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


def put(cwd, files):
    for p, text in files.items():
        full = os.path.join(cwd, p)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)


def commit(cwd, files, msg="c", remove=()):
    put(cwd, files)
    for p in remove:
        os.remove(os.path.join(cwd, p))
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


OK_RUNNER = lambda argv: (0, '{"ok": true, "status": "ok"}')  # noqa: E731
BAD_LOG = lambda argv: (1, '{"ok": false, "errors": ["dup id"]}')  # noqa: E731


def report(repo, base, head, runner=OK_RUNNER):
    return cc.build_report(cc.run_checks(repo, base, head, runner))


repo = tempfile.mkdtemp()
try:
    git(repo, "init", "-q")
    base = commit(repo, {"README.md": "x\n", P: DEC, LS: "one\n", f"theses/{R}/THESIS.md": "old\n"})
    git(repo, "checkout", "-q", "-b", "pr")
    h1 = commit(repo, {P: DEC.replace("Outcome: open", "Outcome: HIT")})
    rep = report(repo, base, h1)
    check("git: outcome-only close passes", rep["ok"], rep["failures"])
    by = {c["name"]: c["status"] for c in rep["checks"]}
    check("git: decision_log check ran", by["decision_log_form"] == "pass", by)

    h2 = commit(repo, {P: DEC.replace("WAIT", "BUY")})
    rep = report(repo, base, h2)
    check("git: stance edit fails", not rep["ok"] and any("forecasts_immutable" in x for x in rep["failures"]), rep["failures"])

    rep = report(repo, base, h1, BAD_LOG)
    check("git: decision_log errors fail", not rep["ok"] and any("decision_log_form" in x for x in rep["failures"]), rep["failures"])

    git(repo, "checkout", "-q", "-b", "pr2", base)
    h3 = commit(repo, {}, remove=[P])
    rep = report(repo, base, h3)
    check("git: deleted decision fails", not rep["ok"], rep["failures"])

    git(repo, "checkout", "-q", "-b", "pr3", base)
    h4 = commit(repo, {f"theses/{R}/_build.py": "print(1)\n", f"theses/{R}/ibkr_raw.json": "{}\n",
                       "theses/2026-11-12-OLD/_build.py": "print(1)\n"})
    rep = report(repo, base, h4)
    msgs = " | ".join(rep["failures"])
    check("git: run-folder code and raw dump fail", "_build.py" in msgs and "ibkr_raw.json" in msgs, msgs)
    check("git: old run reported as skipped", any("2026-11-12-OLD: skipped (before cutoff)" in (c.get("note") or "")
                                                    for c in rep["checks"]), rep["checks"])
    check("git: old run's .py not flagged", "2026-11-12-OLD" not in msgs, msgs)
    check("git: decision_log skipped when decisions/ untouched",
          {c["name"]: c["status"] for c in rep["checks"]}["decision_log_form"] == "skip")

    git(repo, "checkout", "-q", "-b", "pr4", base)
    h5 = commit(repo, {"tools/x.py": "pass\n"})
    check("git: unrelated PR passes", report(repo, base, h5)["ok"])
    # three-dot semantics: a later change on the base branch must not look like a PR edit
    git(repo, "checkout", "-q", "-")
    git(repo, "checkout", "-q", "-b", "main2", base)
    mainhead = commit(repo, {P: DEC.replace("WAIT", "SELL")})
    git(repo, "checkout", "-q", "pr4")
    check("git: base-side changes ignored (three-dot)", report(repo, mainhead, "pr4")["ok"])

    # end-to-end CLI exit codes
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "contract_check.py"),
                        "--repo", repo, "--base", base, "--head", "pr4"],
                       capture_output=True, encoding="utf-8", env=env)
    check("cli: exit 0 and JSON on pass", r.returncode == 0 and json.loads(r.stdout)["ok"] is True, r.stdout + r.stderr)
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "contract_check.py"),
                        "--repo", repo, "--base", base, "--head", "pr3"],
                       capture_output=True, encoding="utf-8", env=env)
    check("cli: exit 1 on failure", r.returncode == 1 and json.loads(r.stdout)["failures"], r.stdout + r.stderr)
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "contract_check.py"),
                        "--repo", repo, "--base", "nonexistent-ref", "--head", "pr3"],
                       capture_output=True, encoding="utf-8", env=env)
    check("cli: bad ref exits 1", r.returncode == 1, r.stdout)
finally:
    shutil.rmtree(repo, ignore_errors=True)


# --- merge_pr.decide -------------------------------------------------------------------------
def cr(name, status="COMPLETED", conclusion="SUCCESS", at="2026-11-13T10:00:00Z"):
    c = {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
         "startedAt": "2026-11-13T09:00:00Z"}
    c["completedAt"] = at if status == "COMPLETED" else "0001-01-01T00:00:00Z"
    return c


def dec(rollup, files):
    return mp.decide(mp.normalise(rollup), files)


CODE = ["tools/x.py"]
THESES = ["theses/2026-11-13-X/THESIS.md"]
green = [cr("CI ok"), cr("gitleaks"), cr("gate")]
v, _ = dec([cr("test (3.12)"), cr("lint"), cr("gitleaks"), cr("gate")], CODE)
check("merge: CI ok not yet created (the #278 race) -> wait", v == "wait", v)
v, why = dec([cr("test (3.12)", "IN_PROGRESS", None), cr("gitleaks"), cr("gate"), cr("CI ok")], CODE)
check("merge: a job still running -> wait", v == "wait" and "test (3.12)" in why[0], (v, why))
v, _ = dec(green, CODE)
check("merge: all green -> go", v == "go", v)
v, _ = dec([cr("CI ok"), cr("gitleaks"), cr("gate", conclusion="SKIPPED")], ["README.md", "AGENTS.md"])
check("merge: gate legitimately skipped -> go", v == "go", v)
v, _ = dec([cr("CI ok"), cr("gitleaks"), cr("gate", conclusion="SKIPPED")], THESES)
check("merge: gate skipped though theses/ changed -> not go", v != "go", v)
v, _ = dec([cr("CI ok"), cr("gitleaks"), cr("gate", conclusion="SKIPPED")], None)
check("merge: gate skipped, files unknown -> not go", v != "go", v)
v, why = dec([cr("CI ok", conclusion="FAILURE"), cr("gitleaks"), cr("gate")], CODE)
check("merge: failed check -> fail", v == "fail" and "CI ok" in why[0], (v, why))
for concl in ("CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"):
    v, _ = dec([cr("lint", conclusion=concl)] + green, CODE)
    check(f"merge: {concl} -> fail", v == "fail", v)
v, _ = dec([cr("gate", conclusion="FAILURE", at="2026-11-13T10:00:00Z"),
            cr("gate", conclusion="SUCCESS", at="2026-11-13T10:05:00Z"), cr("CI ok"), cr("gitleaks")], CODE)
check("merge: re-run success supersedes old failure -> go", v == "go", v)
v, _ = dec([cr("gate", conclusion="SUCCESS", at="2026-11-13T10:00:00Z"),
            cr("gate", conclusion="FAILURE", at="2026-11-13T10:05:00Z"), cr("CI ok"), cr("gitleaks")], CODE)
check("merge: later failure supersedes old success -> fail", v == "fail", v)
v, _ = dec([cr("gate", conclusion="FAILURE", at="2026-11-13T10:00:00Z"),
            cr("gate", "IN_PROGRESS", None), cr("CI ok"), cr("gitleaks")], CODE)
check("merge: re-run in progress after failure -> wait", v == "wait", v)
v, _ = dec([cr("CI ok"), cr("gitleaks"), cr("gate"), cr("optional", "QUEUED", None)], CODE)
check("merge: any queued check -> wait", v == "wait", v)
v, _ = dec([{"__typename": "StatusContext", "context": "CI ok", "state": "SUCCESS"}] + green[1:], CODE)
check("merge: StatusContext shape handled", v == "go", v)

# --- merge_pr.run: dry-run never merges, refusals, timeout -----------------------------------
calls = []


def fake_gh_factory(pr):
    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "view"):
            return json.dumps(pr)
        return ""
    return gh


def pr_json(**kw):
    base = {"state": "OPEN", "isDraft": False, "headRefOid": "abc123def", "mergeable": "MERGEABLE",
            "statusCheckRollup": green, "files": [{"path": "tools/x.py"}]}
    base.update(kw)
    return base


quiet = lambda m: None  # noqa: E731
code_, out = mp.run(1, dry_run=True, gh=fake_gh_factory(pr_json()), sleep=lambda s: None, log=quiet)
check("merge run: dry-run go, never calls merge",
      code_ == 0 and out["result"] == "dry-run-go" and not any(c[1] == "merge" for c in calls if len(c) > 1), (code_, out, calls))
calls.clear()
code_, out = mp.run(1, gh=fake_gh_factory(pr_json()), sleep=lambda s: None, log=quiet)
check("merge run: go merges once with --merge",
      code_ == 0 and out["result"] == "merged" and [c for c in calls if c[1] == "merge"] == [
          ("pr", "merge", "1", "--merge", "--match-head-commit", "abc123def")], (out, calls))
for label, kw in (("closed", {"state": "MERGED"}), ("draft", {"isDraft": True}), ("conflicting", {"mergeable": "CONFLICTING"})):
    calls.clear()
    code_, out = mp.run(1, gh=fake_gh_factory(pr_json(**kw)), sleep=lambda s: None, log=quiet)
    check(f"merge run: {label} PR refused, no merge", code_ == 1 and out["result"] == "refused"
          and not any(c[1] == "merge" for c in calls), (code_, out))
calls.clear()
code_, out = mp.run(1, gh=fake_gh_factory(pr_json(statusCheckRollup=[cr("lint", conclusion="FAILURE")] + green)),
                    sleep=lambda s: None, log=quiet)
check("merge run: failing check exits 1, no merge", code_ == 1 and out["result"] == "failed"
      and not any(c[1] == "merge" for c in calls), (code_, out))
ticks = iter(range(0, 10000, 400))
code_, out = mp.run(1, timeout_min=1, gh=fake_gh_factory(pr_json(statusCheckRollup=[cr("lint")])),
                    sleep=lambda s: None, clock=lambda: next(ticks), log=quiet)
check("merge run: timeout exits 2", code_ == 2 and out["result"] == "timeout", (code_, out))

print("FAILED: " + ", ".join(FAILURES) if FAILURES else "ALL CONTRACT TESTS PASSED")
sys.exit(1 if FAILURES else 0)
