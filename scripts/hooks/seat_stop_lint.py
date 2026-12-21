"""SubagentStop hook: a committee seat that stops with a broken report is sent back to fix it, at most twice.

Wired in .claude/settings.json for every subagent. Claude Code sends the hook input as JSON on stdin
({"agent_type", "agent_id", "agent_transcript_path", "cwd", "stop_hook_active", ...}). For a committee
seat (a name with a generated file in .claude/agents/), the hook reads the `REPORT_PATH:` line of the
seat's spawn prompt (tools/spawn.py writes one into every prompt) and lints that one report with
tools/verdicts.lint_report, the per-seat half of `verdicts.py lint`:

  * the report is missing, or its VERDICT block is missing or breaks the contract, or a strict-run
    voting seat gives a fair value without `fv_method` -> the stop is blocked with the errors as the
    reason, and the seat fixes its own report. At most MAX_BLOCKS times per subagent;
  * after that, or when the report passes, the stop is allowed. The step-3 lint and the ORCHESTRATOR
    re-spawn rule then take over, as before.

Round-1 isolation hits are recorded but never sent back: asking a seat to delete a mention of the
house view would hide a breach, not undo it (seat_read_guard.py prevents the read in the first place;
the run lint still reports the hit).

Each check is recorded in <run>/.gate/<agent_id>.json (git-ignored); tools/run_trace.py copies it
into the seat's trace row. Fails open: any internal problem is written to stderr and the stop is
allowed. Standard library only, so any Python 3 on PATH can run it.
"""
import datetime
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
TOOLS = os.path.join(ROOT, "tools")
AGENTS = os.path.join(ROOT, ".claude", "agents")
MAX_BLOCKS = 2
GATE_DIR = ".gate"
REPORT_PATH_RE = re.compile(r"REPORT_PATH:\s*`?([^\s`]+\.md)")


def committee(agents_dir=AGENTS):
    try:
        # perf-*: the performance desk's agents, which are not committee seats
        return {f[:-3] for f in os.listdir(agents_dir) if f.endswith(".md") and not f.startswith("perf-")}
    except OSError:
        return set()


def report_path(prompt, cwd=None):
    """Absolute path of the report the spawn prompt names, or None. Relative paths are tried against
    the subagent's cwd, then this checkout."""
    m = REPORT_PATH_RE.search(prompt or "")
    if not m:
        return None
    p = m.group(1)
    if os.path.isabs(p):
        return os.path.normpath(p)
    for base in (cwd, ROOT):
        if base and os.path.isdir(os.path.join(base, os.path.dirname(p))):
            return os.path.normpath(os.path.join(base, p))
    return os.path.normpath(os.path.join(cwd or ROOT, p))


def gate_path(run_dir, agent_id):
    return os.path.join(run_dir, GATE_DIR, f"{agent_id or 'unknown'}.json")


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def reason_text(rel, res, n):
    if res["status"] == "missing":
        head = f"There is no report at {rel}. Write your full report there, ending with the VERDICT block"
    else:
        head = f"Your report at {rel} does not pass the committee lint"
    lines = [f"{head} (stop check {n} of {MAX_BLOCKS}). Fix the report file itself, then stop again:"]
    lines += [f"- {e}" for e in res["errors"][:12]]
    lines.append("Keep your analysis and your call; correct only what the errors name, per the verdict "
                 "contract. Do not start a new analysis.")
    return "\n".join(lines)


def decide(payload, seats, now=None):
    """-> (block: bool, reason: str|None, record: dict|None). record is None when the hook does not apply."""
    seat_type = payload.get("agent_type")
    if not seat_type or seat_type not in seats:
        return False, None, None
    sys.path.insert(0, TOOLS)
    import run_trace
    import verdicts
    tpath = payload.get("agent_transcript_path")
    if not tpath or not os.path.isfile(tpath):
        return False, None, None
    rows, _ = run_trace.read_jsonl(tpath)
    rp = report_path(run_trace.first_prompt(rows), payload.get("cwd"))
    if not rp or os.path.basename(os.path.dirname(rp)) != "reports":
        return False, None, None
    run_dir = os.path.dirname(os.path.dirname(rp))
    if not os.path.isdir(run_dir):
        return False, None, None
    stem = os.path.splitext(os.path.basename(rp))[0]
    res = verdicts.lint_report(run_dir, stem)
    gp = gate_path(run_dir, payload.get("agent_id"))
    rec = _load(gp) or {"seat": stem, "agent_type": seat_type, "agent_id": payload.get("agent_id"),
                        "blocks": 0, "checks": []}
    block = res["status"] != "ok" and rec.get("blocks", 0) < MAX_BLOCKS
    if block:
        rec["blocks"] = rec.get("blocks", 0) + 1
    now = now or datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    rec["checks"].append({"at": now.isoformat().replace("+00:00", "Z"), "status": res["status"],
                          "errors": res["errors"][:12], "warnings": res["warnings"][:5],
                          "isolation": res["isolation"][:5], "blocked": block})
    rec["final"] = None if block else res["status"]
    os.makedirs(os.path.dirname(gp), exist_ok=True)
    tmp = gp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, gp)
    rel = os.path.relpath(rp, ROOT) if rp.startswith(ROOT + os.sep) else rp
    return block, (reason_text(rel, res, rec["blocks"]) if block else None), rec


def main(stdin_text):
    payload = json.loads(stdin_text or "{}")
    block, reason, _ = decide(payload if isinstance(payload, dict) else {}, committee())
    if block:
        print(json.dumps({"decision": "block", "reason": reason}))


if __name__ == "__main__":
    try:
        main(sys.stdin.read())
    except Exception as e:  # fail open: a gate bug must never strand a seat
        print(f"seat_stop_lint: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(0)
