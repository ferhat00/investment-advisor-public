"""Post-merge audit: which recently merged PRs went in without their checks green?

.github/rulesets/main.json makes the same checks required on main, but only once the owner applies
it and only if the GitHub plan enforces rulesets on private repos. This is the detective control
behind that: it lists PRs merged in the last N days where a required check

  * is missing                       (never reported on the head commit),
  * did not conclude success         (failure / cancelled / timed_out / ...),
  * was skipped although the PR touched paths that check exists for, or
  * completed AFTER the merge        (merged on a pending check -- the #273/#274 pattern).

Read-only: it only calls GET endpoints through the `gh` CLI. The workflow that runs it owns the
single write (opening / commenting on one tracking issue).

Usage:
  python scripts/merge_audit.py [--days 7] [--repo owner/name] [--json out.json] [--md out.md]
Exit code: 0 clean, 1 findings, 2 could not audit.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

# check name -> ERE of paths that make a SKIPPED conclusion suspicious. None = never legitimately
# skipped. The names must match .github/rulesets/main.json (tested). Keep the patterns
# in step with the PATTERN lines in .github/workflows/{ci,limits-gate}.yml.
REQUIRED = {
    "CI ok": None,
    "gitleaks": None,
    "gate": r"^(theses|tools)/|^tests/test_limits_gate\.py$|^requirements\.txt$"
            r"|^\.github/(scripts/|workflows/limits-gate\.yml$)",
}


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def _latest(checks, name):
    """Latest run of a check by completion time (a re-run supersedes the earlier attempt);
    a run that never completed sorts last so a pending re-run is not hidden by an old pass."""
    runs = [c for c in checks if c.get("name") == name]
    if not runs:
        return None
    return max(runs, key=lambda c: (c.get("completed_at") is None, c.get("completed_at") or ""))


def audit_pr(pr, required=None):
    """Findings for one merged PR: [{check, kind, detail}]. Pure -- no I/O.

    pr = {number, title, merged_at, checks: [{name, conclusion, completed_at}], files?: [path]}
    `files` absent means unknown, and unknown is treated as "the check applied".
    """
    required = REQUIRED if required is None else required
    merged = _ts(pr.get("merged_at"))
    files = pr.get("files")
    out = []
    for name, pattern in required.items():
        c = _latest(pr.get("checks") or [], name)
        if c is None:
            out.append({"check": name, "kind": "missing", "detail": "no check run on the head commit"})
            continue
        done, concl = _ts(c.get("completed_at")), c.get("conclusion")
        if done is None or (merged and done > merged):
            when = c.get("completed_at") or "never"
            out.append({"check": name, "kind": "merged_before_check",
                        "detail": f"merged {pr.get('merged_at')}, check completed {when}"})
            continue
        if concl == "success":
            continue
        if concl == "skipped":
            applies = (pattern is None or files is None
                       or any(re.search(pattern, f) for f in files))
            if applies:
                out.append({"check": name, "kind": "skipped",
                            "detail": "skipped although the PR touched paths it covers"
                                      if files is not None else "skipped (changed files unknown)"})
            continue
        out.append({"check": name, "kind": "not_success", "detail": f"conclusion={concl}"})
    return out


def build_report(prs, asof=None, days=None):
    rows = []
    for pr in prs:
        f = audit_pr(pr)
        if f:
            rows.append({"number": pr["number"], "title": pr.get("title"),
                         "merged_at": pr.get("merged_at"), "findings": f})
    return {"asof": asof or datetime.now(timezone.utc).date().isoformat(), "days": days,
            "required_checks": sorted(REQUIRED), "prs_audited": len(prs),
            "prs_flagged": len(rows), "ok": not rows, "flagged": rows}


def render_markdown(rep):
    if rep["ok"]:
        return f"Merge audit {rep['asof']}: {rep['prs_audited']} merged PR(s), all required checks green.\n"
    lines = [f"Merge audit {rep['asof']}: {rep['prs_flagged']} of {rep['prs_audited']} merged PR(s) "
             "went in without every required check green.", "",
             "| PR | Merged | Check | Problem |", "|---|---|---|---|"]
    for r in rep["flagged"]:
        for f in r["findings"]:
            lines.append(f"| #{r['number']} {r['title'] or ''} | {r['merged_at']} | {f['check']} "
                         f"| {f['kind']}: {f['detail']} |")
    lines += ["", "Before merging: `python scripts/merge_pr.py <n>` (ORCHESTRATOR.md, Defaults). It waits "
                  "for `CI ok`, `gate` and `gitleaks` by name; `gh pr checks --watch` alone can return "
                  "before `CI ok` has been created."]
    return "\n".join(lines) + "\n"


def _gh(path):
    r = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github+json", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout)


MAX_PAGES = 10      # 1000 closed PRs; a hard stop so a pagination bug cannot loop forever
PER_PAGE = 100


def _walk_pages(fetch_page, cutoff, max_pages=MAX_PAGES):
    """Merged PRs (newest-updated first) until the lookback window is covered.

    fetch_page(n) -> list of PR dicts for 1-based page n (empty / short = no more pages). Stops when
    a page is short or empty, when a page's oldest *updated* date is before the cutoff (a PR merged
    in the window was updated no earlier than its merge), or at max_pages.
    """
    out = []
    for n in range(1, max_pages + 1):
        page = fetch_page(n)
        for p in page:
            merged = _ts(p.get("merged_at"))
            if merged is not None and merged >= cutoff:
                out.append(p)
        if len(page) < PER_PAGE:
            break
        stamps = [_ts(p.get("updated_at") or p.get("merged_at") or p.get("closed_at")) for p in page]
        oldest = min((t for t in stamps if t is not None), default=None)
        if oldest is not None and oldest < cutoff:
            break
    return out


def fetch_merged(repo, days, gh=_gh, max_pages=MAX_PAGES):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    def page(n):
        return gh(f"repos/{repo}/pulls?state=closed&base=main&sort=updated&direction=desc"
                  f"&per_page={PER_PAGE}&page={n}")

    prs = []
    for p in _walk_pages(page, cutoff, max_pages):
        sha = p["head"]["sha"]
        runs = gh(f"repos/{repo}/commits/{sha}/check-runs?per_page=100").get("check_runs", [])
        files = [f["filename"] for f in gh(f"repos/{repo}/pulls/{p['number']}/files?per_page=100")]
        prs.append({"number": p["number"], "title": p.get("title"), "merged_at": p["merged_at"],
                    "files": files if len(files) < 100 else None,   # truncated list = unknown
                    "checks": [{"name": c["name"], "conclusion": c.get("conclusion"),
                                "completed_at": c.get("completed_at")} for c in runs]})
    return prs


def _run(a):
    """0 clean, 1 findings. Raises on anything unexpected (main turns that into exit 2)."""
    prs = fetch_merged(a.repo, a.days)
    rep = build_report(prs, days=a.days)
    md = render_markdown(rep)
    for path, text in ((a.json_out, json.dumps(rep, indent=2) + "\n"), (a.md_out, md)):
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
    print(md, end="")
    return 0 if rep["ok"] else 1


def main():
    """Exit 0 clean, 1 findings (report written), 2 the audit itself failed (reason on stderr)."""
    ap = argparse.ArgumentParser(description="Audit recently merged PRs for non-green checks.")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--repo", default=os.environ.get("GH_REPO") or os.environ.get("GITHUB_REPOSITORY"))
    ap.add_argument("--json", dest="json_out")
    ap.add_argument("--md", dest="md_out")
    a = ap.parse_args()
    if not a.repo:
        print("merge_audit: no repo: pass --repo or set GH_REPO", file=sys.stderr)
        return 2
    # A stale report from an earlier run must never be mistaken for this run's findings.
    for path in (a.json_out, a.md_out):
        if path and os.path.exists(path):
            os.remove(path)
    try:
        return _run(a)
    except Exception as exc:  # noqa: BLE001 - any failure is "could not audit", never "findings"
        print(f"merge_audit: audit failed: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
