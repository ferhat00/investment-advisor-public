"""Tests for scripts/hooks/seat_write_guard.py (a committee seat writes only its own report and
scratch) and its wiring in .claude/settings.json. Offline, synthetic hook inputs.

  python tests/test_seat_write_guard.py
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "hooks"))
import seat_write_guard as sg  # noqa: E402

FAILS = 0
RUN = "/repo/theses/2026-12-10-ACME"


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {detail}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def p(seat, path, tool="Write", cwd="/repo"):
    d = {"tool_name": tool, "tool_input": {"file_path": path}, "cwd": cwd}
    if seat:
        d["agent_type"] = seat
    return d


def test_decide():
    seats = sg.committee()
    check("committee list read from .claude/agents", {"fundamental", "tail-risk", "cro"} <= seats, str(len(seats)))
    blocked = lambda payload: sg.decide(payload, seats)[0]  # noqa: E731
    check("own report allowed", not blocked(p("fundamental", f"{RUN}/reports/fundamental.md")))
    check("own report via relative path from the run folder", not blocked(p("fundamental", "reports/fundamental.md", cwd=RUN)))
    check("own report in a worktree run folder",
          not blocked(p("tail-risk", "/repo/.claude/worktrees/x/theses/2026-12-10-ACME/reports/tail-risk.md")))
    check("round-2 stems allowed (redteam-*, <seat>-r2, cro-postdraft)",
          not blocked(p("tail-risk", f"{RUN}/reports/redteam-tail.md"))
          and not blocked(p("growth", f"{RUN}/reports/redteam-bull.md"))
          and not blocked(p("quant-researcher", f"{RUN}/reports/quant-researcher-r2.md"))
          and not blocked(p("cro", f"{RUN}/reports/cro-postdraft.md")))
    check("run scratch allowed", not blocked(p("quant-researcher", f"{RUN}/scratch/replicate.py")))
    check("temp scratchpad allowed", not blocked(p("tail-risk", os.path.join(tempfile.gettempdir(), "s", "ah.py"))))
    check("another seat's report blocked", blocked(p("fundamental", f"{RUN}/reports/forensic-bear.md")))
    check("the digest and house view blocked", blocked(p("fundamental", f"{RUN}/SHARED_DIGEST.md"))
          and blocked(p("cro", f"{RUN}/HOUSE_VIEW.md", tool="Edit")))
    check("decisions/, tools/, config/ blocked", blocked(p("cro", "/repo/decisions/DEC-1.md"))
          and blocked(p("cro", "/repo/tools/x.py")) and blocked(p("cro", "/repo/config/policy.json")))
    check("path traversal normalised before judging", blocked(p("fundamental", f"{RUN}/reports/../SHARED_DIGEST.md")))
    check("main session is not judged", not blocked(p(None, "/repo/decisions/DEC-1.md")))
    check("non-committee subagents are not judged",
          not blocked(p("general-purpose", f"{RUN}/baseline.json")) and not blocked(p("Explore", "/repo/x")))
    check("non-write tools are not judged", not blocked({"tool_name": "Read", "agent_type": "cro", "tool_input": {}}))
    check("a seat write with no path is blocked", blocked({"tool_name": "Write", "agent_type": "cro", "tool_input": {}}))
    check("NotebookEdit path read", blocked({"tool_name": "NotebookEdit", "agent_type": "cro",
                                             "tool_input": {"notebook_path": "/repo/x.ipynb"}, "cwd": "/repo"}))


def test_cli_and_wiring():
    hook = os.path.join(ROOT, "scripts", "hooks", "seat_write_guard.py")

    def run(payload):
        r = subprocess.run([sys.executable, hook], input=payload, capture_output=True, text=True)
        return r.returncode, r.stderr
    rc, err = run(json.dumps(p("fundamental", f"{RUN}/SHARED_DIGEST.md")))
    check("CLI: blocked write -> exit 2 with a reason", rc == 2 and "seat write rule" in err, f"{rc} {err}")
    rc, err = run(json.dumps(p("fundamental", f"{RUN}/reports/fundamental.md")))
    check("CLI: own report -> exit 0, silent", rc == 0 and not err.strip(), f"{rc} {err}")
    rc, _ = run("not json")
    check("CLI: unreadable input fails closed", rc == 2)
    with open(os.path.join(ROOT, ".claude", "settings.json"), encoding="utf-8") as fh:
        pre = json.load(fh)["hooks"]["PreToolUse"]
    mine = [h for e in pre if "Write" in e.get("matcher", "") and "Edit" in e.get("matcher", "")
            for h in e.get("hooks", []) if "seat_write_guard.py" in h.get("command", "")]
    check("PreToolUse on Write/Edit runs seat_write_guard.py and fails closed",
          len(mine) == 1 and mine[0].get("onFailure") == "block", json.dumps(pre)[:200])


if __name__ == "__main__":
    test_decide()
    test_cli_and_wiring()
    print(f"{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)
