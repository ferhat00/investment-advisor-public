"""Offline tests for .github/scripts/changed_paths.sh and scripts/merge_audit.py.

The path filter decides whether CI and the limits gate run at all, so its failure mode matters
more than its happy path: on #273/#274 the PR merged before the job started, the diff range
collapsed to nothing, and the gate skipped itself. An empty diff must mean "run".

Run: python tests/test_changed_paths.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
SCRIPT = os.path.join(ROOT, ".github", "scripts", "changed_paths.sh")
FAILURES = []
SKIPS = []


def check(name, got, want):
    ok = got == want
    print(f"{'ok  ' if ok else 'FAIL'}  {name}  got={got!r} want={want!r}")
    if not ok:
        FAILURES.append(name)


def git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                       cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


def commit(cwd, path, text, msg):
    full = os.path.join(cwd, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


BASH = shutil.which("bash")


def _posix(path):
    """Path Git Bash can write (drive letter becomes /c/...) on Windows, unchanged elsewhere."""
    if os.name != "nt":
        return path
    drive, rest = os.path.splitdrive(os.path.abspath(path))
    return "/" + drive[0].lower() + rest.replace("\\", "/") if drive else path.replace("\\", "/")


def run_filter(cwd, pattern, **env):
    """Run changed_paths.sh and return (the `run=...` line it wrote to GITHUB_OUTPUT, its stdout).

    The script appends to $GITHUB_OUTPUT and echoes a human line to stdout. Reading the output file
    (as Actions does) is the faithful check; with GITHUB_OUTPUT unset the script writes to
    /dev/stdout, which under Git Bash on Windows reorders/loses against the echo line."""
    e = {k: v for k, v in os.environ.items() if k not in ("GITHUB_OUTPUT", "EVENT", "BASE_REF",
                                                            "BASE_SHA", "HEAD_SHA")}
    e.update(env)
    fd, outfile = tempfile.mkstemp(prefix="gh_output_")
    os.close(fd)
    e["GITHUB_OUTPUT"] = _posix(outfile)
    try:
        r = subprocess.run([BASH, _posix(SCRIPT), pattern], cwd=cwd, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", env=e)
        with open(outfile, encoding="utf-8", newline="") as fh:
            written = fh.read().replace("\r", "").splitlines()
    finally:
        os.remove(outfile)
    out = (r.stdout or "").replace("\r", "")
    return (written[0] if written else ""), out


def test_filter():
    if not BASH:
        print("SKIP  changed_paths.sh checks (no bash)")
        SKIPS.append("test_filter")
        return
    tmp = tempfile.mkdtemp(prefix="cp_")
    try:
        origin = os.path.join(tmp, "origin")
        os.makedirs(origin)
        git(origin, "init", "-q", "-b", "main")
        base = commit(origin, "README.md", "x\n", "base")
        work = os.path.join(tmp, "work")
        git(tmp, "clone", "-q", origin, work)
        git(work, "checkout", "-q", "-b", "feature")
        head = commit(work, "theses/2026-01-01-X/portfolio_context.json", "{}\n", "run")
        pat = r"^(theses|tools)/"

        first, _ = run_filter(work, pat, EVENT="push")
        check("non-PR event fails open", first, "run=true")

        first, _ = run_filter(work, pat, EVENT="pull_request", BASE_REF="main")
        check("matching path (branch range)", first, "run=true")
        first, _ = run_filter(work, pat, EVENT="pull_request", BASE_REF="main",
                              BASE_SHA=base, HEAD_SHA=head)
        check("matching path (sha range)", first, "run=true")

        first, _ = run_filter(work, r"^docs/", EVENT="pull_request", BASE_REF="main",
                              BASE_SHA=base, HEAD_SHA=head)
        check("non-matching path skips", first, "run=false")

        # Replay #273/#274: the PR merges before the job starts, so origin/main == HEAD.
        git(origin, "pull", "-q", work, "feature")
        git(work, "fetch", "-q", "origin")
        first, out = run_filter(work, pat, EVENT="pull_request", BASE_REF="main")
        check("merged-before-run, branch range: empty diff fails open", first, "run=true")
        check("...and says why", "0 changed files" in out, True)
        first, _ = run_filter(work, pat, EVENT="pull_request", BASE_REF="main",
                              BASE_SHA=base, HEAD_SHA=head)
        check("merged-before-run, sha range still sees the files", first, "run=true")

        first, _ = run_filter(work, pat, EVENT="pull_request", BASE_REF="main",
                              BASE_SHA="0" * 40, HEAD_SHA=head)
        check("unknown base sha falls back to branch range (fails open)", first, "run=true")
        first, _ = run_filter(work, pat, EVENT="pull_request", BASE_REF="nope")
        check("git error fails open", first, "run=true")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_merge_audit():
    import merge_audit as ma

    def pr(n, merged, checks):
        return {"number": n, "title": f"PR {n}", "merged_at": merged, "checks": checks}

    def ck(name, conclusion, completed):
        return {"name": name, "conclusion": conclusion, "completed_at": completed}

    good = pr(1, "2026-11-11T11:10:00Z", [ck("CI ok", "success", "2026-11-11T11:05:00Z"),
                                          ck("gate", "success", "2026-11-11T11:04:00Z"),
                                          ck("gitleaks", "success", "2026-11-11T11:03:00Z")])
    check("clean PR has no findings", ma.audit_pr(good), [])

    early = pr(274, "2026-11-11T11:01:55Z", [ck("CI ok", "success", "2026-11-11T11:03:38Z"),
                                             ck("gate", "skipped", "2026-11-11T11:02:10Z"),
                                             ck("gitleaks", "success", "2026-11-11T11:00:00Z")])
    kinds = sorted(f["kind"] for f in ma.audit_pr(early))
    check("#274 replay: merged before CI ok and before the gate job ran",
          kinds, ["merged_before_check", "merged_before_check"])

    failed = pr(3, "2026-11-11T12:00:00Z", [ck("CI ok", "failure", "2026-11-11T11:00:00Z"),
                                            ck("gate", "success", "2026-11-11T11:00:00Z"),
                                            ck("gitleaks", "success", "2026-11-11T11:00:00Z")])
    check("failed required check", [f["kind"] for f in ma.audit_pr(failed)], ["not_success"])

    missing = pr(4, "2026-11-11T12:00:00Z", [ck("CI ok", "success", "2026-11-11T11:00:00Z")])
    check("missing required checks", sorted(f["check"] for f in ma.audit_pr(missing)),
          ["gate", "gitleaks"])
    check("...kind", {f["kind"] for f in ma.audit_pr(missing)}, {"missing"})

    docs = dict(pr(7, "2026-11-11T12:00:00Z", [ck("CI ok", "success", "2026-11-11T11:00:00Z"),
                                               ck("gate", "skipped", "2026-11-11T11:00:00Z"),
                                               ck("gitleaks", "success", "2026-11-11T11:00:00Z")]),
                files=["README.md"])
    check("gate legitimately skipped on a docs-only PR", ma.audit_pr(docs), [])
    docs["files"] = ["theses/2026-11-11-KO/THESIS.md"]
    check("gate skipped on a thesis PR is flagged", [f["kind"] for f in ma.audit_pr(docs)],
          ["skipped"])

    pending = pr(5, "2026-11-11T12:00:00Z", [ck("CI ok", None, None),
                                             ck("gate", "success", "2026-11-11T11:00:00Z"),
                                             ck("gitleaks", "success", "2026-11-11T11:00:00Z")])
    check("never-completed check", [f["kind"] for f in ma.audit_pr(pending)],
          ["merged_before_check"])

    rerun = pr(6, "2026-11-11T12:00:00Z", [ck("gate", "failure", "2026-11-11T10:00:00Z"),
                                           ck("gate", "success", "2026-11-11T11:00:00Z"),
                                           ck("CI ok", "success", "2026-11-11T11:00:00Z"),
                                           ck("gitleaks", "success", "2026-11-11T11:00:00Z")])
    check("latest run of a re-run check wins", ma.audit_pr(rerun), [])

    rep = ma.build_report([good, early, failed], asof="2026-11-12")
    check("report counts", (rep["prs_audited"], rep["prs_flagged"]), (3, 2))
    check("report ok flag", rep["ok"], False)
    md = ma.render_markdown(rep)
    check("markdown names the flagged PR", "#274" in md and "#1 " not in md, True)
    check("clean report is ok", ma.build_report([good], asof="2026-11-12")["ok"], True)


def test_audit_paging():
    import merge_audit as ma
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)

    def pr(n, age_days, merged=True):
        t = (now - timedelta(days=age_days)).isoformat()
        return {"number": n, "merged_at": t if merged else None, "updated_at": t}

    def pager(pages):
        calls = []

        def fetch(n):
            calls.append(n)
            return pages[n - 1] if n <= len(pages) else []
        return fetch, calls

    full = lambda start, age: [pr(start + i, age) for i in range(ma.PER_PAGE)]  # noqa: E731

    # window spans two pages: page 1 all inside, page 2 straddles the cutoff, page 3 never read
    fetch, calls = pager([full(0, 1), full(1000, 6)[:50] + [pr(2000 + i, 9) for i in range(50)],
                          full(3000, 20)])
    got = ma._walk_pages(fetch, cutoff)
    check("paging: window spanning two pages", (len(got), calls), (150, [1, 2]))

    # early stop: first page already reaches before the window -> one call only
    fetch, calls = pager([full(0, 1)[:60] + [pr(500 + i, 30) for i in range(40)], full(1000, 40)])
    got = ma._walk_pages(fetch, cutoff)
    check("paging: early stop on first page", (len(got), calls), (60, [1]))

    # unmerged (closed) PRs are skipped; a short page ends the walk
    fetch, calls = pager([[pr(1, 1), pr(2, 1, merged=False)]])
    check("paging: short page ends, unmerged skipped",
          ([p["number"] for p in ma._walk_pages(fetch, cutoff)], calls), ([1], [1]))

    # page cap: every page is full and inside the window; must stop at the cap
    fetch, calls = pager([full(i * 1000, 1) for i in range(50)])
    got = ma._walk_pages(fetch, cutoff, max_pages=3)
    check("paging: page cap stops the walk", (len(got), calls), (300, [1, 2, 3]))
    check("paging: cap constant is named and finite", 1 <= ma.MAX_PAGES <= 50, True)


def test_audit_exit_codes():
    import contextlib
    import io
    import merge_audit as ma
    real = ma.fetch_merged
    tmp = tempfile.mkdtemp(prefix="ma_")
    md = os.path.join(tmp, "out.md")
    try:
        def run(fetch, *argv):
            ma.fetch_merged = fetch
            sys.argv = ["merge_audit.py", "--repo", "o/r", *argv]
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = ma.main()
            return rc, err.getvalue()

        def boom(*_a, **_k):
            raise RuntimeError("api down")
        with open(md, "w") as fh:
            fh.write("stale findings")
        rc, err = run(boom, "--md", md)
        check("exit 2 when the audit crashes", rc, 2)
        check("...one-line reason on stderr", err.strip().count(chr(10)) == 0 and "api down" in err, True)
        check("...and no stale report left behind", os.path.exists(md), False)

        bad = {"number": 9, "title": "t", "merged_at": "2026-11-11T12:00:00Z", "checks": []}
        rc, _ = run(lambda *a, **k: [bad], "--md", md)
        check("exit 1 on findings", rc, 1)
        check("...report written", os.path.exists(md), True)
        rc, _ = run(lambda *a, **k: [], "--md", md)
        check("exit 0 when clean", rc, 0)
    finally:
        ma.fetch_merged = real
        shutil.rmtree(tmp, ignore_errors=True)


def test_ruleset_matches_audit():
    """The checks GitHub is told to require, the ones merge_pr.py waits for and the ones the audit reports are one
    set, and the ruleset names a branch (an empty include list protects nothing)."""
    import json

    import merge_audit as ma
    with open(os.path.join(ROOT, ".github", "rulesets", "main.json"), encoding="utf-8") as fh:
        rs = json.load(fh)
    rules = {r["type"]: r.get("parameters", {}) for r in rs["rules"]}
    names = {c["context"] for c in rules["required_status_checks"]["required_status_checks"]}
    check("ruleset requires exactly the audited checks", names, set(ma.REQUIRED))
    check("ruleset is active on the default branch", (rs["enforcement"], rs["conditions"]["ref_name"]["include"]),
          ("active", ["~DEFAULT_BRANCH"]))


if __name__ == "__main__":
    test_filter()
    test_ruleset_matches_audit()
    test_merge_audit()
    test_audit_paging()
    test_audit_exit_codes()
    print(f"\n{len(FAILURES)} failure(s), {len(SKIPS)} skipped")
    sys.exit(1 if FAILURES else 0)
