"""Merge a PR only once every required check has actually finished green.

`gh pr checks <n> --watch --fail-fast && gh pr merge <n> --merge` has a race: `--watch` returns as
soon as no LISTED check is pending, but the aggregate `CI ok` job is only created after the test
job ends, so the merge can land seconds before `CI ok` completes (PR #278; the nightly merge audit
flags it). This script polls until every required check (scripts/merge_audit.REQUIRED, the single
source of truth) is present, completed and green, and nothing at all is still running.

Usage: python scripts/merge_pr.py <number> [--timeout-min 25] [--poll-sec 15] [--dry-run]
Exit code: 0 merged (or dry-run go), 1 failed / refused, 2 timed out or could not query.
Read-only apart from the single `gh pr merge`, which --dry-run never calls.
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import merge_audit  # noqa: E402

BAD = {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale", "error"}
GOOD_OR_SKIP = {"success", "skipped"}


def normalise(rollup):
    """gh statusCheckRollup -> [{name, completed, conclusion, completed_at}] (CheckRun and the
    legacy commit-status StatusContext shapes)."""
    out = []
    for c in rollup or []:
        if "context" in c and "name" not in c:       # StatusContext
            state = str(c.get("state", "")).lower()
            out.append({"name": c["context"], "completed": state not in ("pending", "expected"),
                        "conclusion": {"success": "success"}.get(state, state or None),
                        "completed_at": c.get("startedAt") or "1970-01-01T00:00:00Z"})
            continue
        done = str(c.get("status", "")).upper() == "COMPLETED"
        concl = (c.get("conclusion") or "").lower() or None
        out.append({"name": c.get("name"), "completed": done, "conclusion": concl if done else None,
                    "completed_at": (c.get("completedAt") or None) if done else None,
                    "started_at": c.get("startedAt")})
    return [c for c in out if c["name"]]


def _latest_per_name(checks):
    by = {}
    for c in checks:
        by.setdefault(c["name"], []).append(c)
    # a re-run supersedes the earlier attempt; one still running outranks any finished attempt
    return {n: merge_audit._latest(runs, n) for n, runs in by.items()}


def decide(checks, files, required=None):
    """("go" | "wait" | "fail", reasons). Pure. checks = normalise() output; files = changed
    paths, or None when unknown (a skip is then never excused)."""
    required = merge_audit.REQUIRED if required is None else required
    latest = _latest_per_name(checks)
    fails = [f"{n}: {c['conclusion']}" for n, c in latest.items()
             if c["completed"] and c["conclusion"] in BAD]
    if fails:
        return "fail", fails
    waits = [f"{n}: still running" for n, c in latest.items() if not c["completed"]]
    waits += [f"{n}: not reported yet" for n in required if n not in latest]
    if waits:
        return "wait", waits
    pr = {"checks": [{"name": n, "conclusion": c["conclusion"], "completed_at": c["completed_at"]}
                     for n, c in latest.items()], "files": files}
    findings = merge_audit.audit_pr(pr, required)
    if findings:
        return "fail", [f"{f['check']}: {f['kind']} ({f['detail']})" for f in findings]
    odd = [f"{n}: conclusion={c['conclusion']}" for n, c in latest.items()
           if n in required and c["conclusion"] not in GOOD_OR_SKIP]
    if odd:
        return "fail", odd
    return "go", ["all required checks green"]


def _gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {r.stderr.strip()[:300]}")
    return r.stdout


def view(number, gh=_gh):
    return json.loads(gh("pr", "view", str(number), "--json",
                         "state,isDraft,headRefOid,mergeable,statusCheckRollup,files"))


def refusal(pr):
    if str(pr.get("state", "")).upper() != "OPEN":
        return f"PR is {pr.get('state')}, not OPEN"
    if pr.get("isDraft"):
        return "PR is a draft"
    if str(pr.get("mergeable", "")).upper() == "CONFLICTING":
        return "PR has merge conflicts"
    return None


def run(number, timeout_min=25, poll_sec=15, dry_run=False, gh=_gh, sleep=time.sleep,
        clock=time.monotonic, log=lambda m: print(m, file=sys.stderr)):
    deadline = clock() + timeout_min * 60
    while True:
        pr = view(number, gh)
        why = refusal(pr)
        if why:
            return 1, {"number": number, "result": "refused", "reasons": [why]}
        files = [f["path"] for f in pr.get("files") or []]
        verdict, reasons = decide(normalise(pr.get("statusCheckRollup")),
                                  files if 0 < len(files) < 100 else None)
        log(f"PR #{number} {pr.get('headRefOid', '')[:8]}: {verdict} - {'; '.join(reasons)[:300]}")
        if verdict == "fail":
            return 1, {"number": number, "result": "failed", "reasons": reasons}
        if verdict == "go":
            sha = pr.get("headRefOid")
            cmd = ["pr", "merge", str(number), "--merge"] + (["--match-head-commit", sha] if sha else [])
            if dry_run:
                log("dry-run: would run: gh " + " ".join(cmd))
                return 0, {"number": number, "result": "dry-run-go", "would_run": "gh " + " ".join(cmd)}
            gh(*cmd)
            return 0, {"number": number, "result": "merged", "head": sha}
        if clock() >= deadline:
            return 2, {"number": number, "result": "timeout", "reasons": reasons}
        sleep(poll_sec)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Merge a PR once every required check is green.")
    ap.add_argument("number", type=int)
    ap.add_argument("--timeout-min", type=float, default=25)
    ap.add_argument("--poll-sec", type=float, default=15)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        code, summary = run(a.number, a.timeout_min, a.poll_sec, a.dry_run)
    except (RuntimeError, OSError, ValueError) as exc:
        code, summary = 2, {"number": a.number, "result": "error", "reasons": [str(exc)]}
    print(json.dumps(summary, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
