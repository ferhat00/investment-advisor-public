"""PR contract check: forecasts stay immutable, run folders carry data not code, runs lint clean.

Decisions in decisions/DEC-*.md are pre-registered forecasts that the scorecard grades later, so
the only edit a merged forecast may ever receive is its `- Outcome:` line (written by
`tools/decision_review.py close`). This check enforces that on every PR, together with a few
neighbouring rules that otherwise live only in prose:

  a. forecasts immutable  decisions/DEC-*.md added-only, or modified on the `- Outcome:` line only;
                          decisions/LESSONS.md and LESSON_EVENTS.md append-only; DECISION_LOG.md
                          `- Outcome:` lines only.
  b. data, not code       run folders dated after STRICT_FROM hold no *.py (except scratch/, which
                          must `sys.path.insert(0,` and never `yf.download(`) and no raw broker dumps.
  c. run-folder lint      `tools/verdicts.py lint` and `tools/provenance_check.py` on touched runs.
  d. decision log form    `tools/decision_log.py check` whenever decisions/ changed.

Pure functions take injected data; the git / subprocess layer is thin. Offline: no network.

Usage:  python scripts/contract_check.py [--base origin/main] [--head HEAD]
Exit code: 0 ok, 1 any failure.
"""
import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

STRICT_FROM = "2026-11-12"          # run folders dated strictly after this are held to (b) and (c)
RUN_RE = re.compile(r"^theses/([A-Za-z0-9._-]+)/")
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
DEC_RE = re.compile(r"^decisions/DEC-[^/]*\.md$")
LESSONS = "decisions/LESSONS.md"
LESSON_EVENTS = "decisions/LESSON_EVENTS.md"
APPEND_ONLY = (LESSONS, LESSON_EVENTS)
LEGACY_LOG = "DECISION_LOG.md"
OUTCOME = "- Outcome:"
RAW_DUMPS = ("ibkr_raw.json", "trade_history.json", "portfolio_context_norm.json")
RAW_GLOBS = ("mcp-*.txt",)
CLIP = 80


def _clip(s, n=CLIP):
    s = s.strip()
    return s if len(s) <= n else s[: n - 3] + "..."


def norm(text):
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _check(name, failures, skipped=None, note=None):
    st = "fail" if failures else ("skip" if skipped else "pass")
    out = {"name": name, "status": st}
    if failures:
        out["failures"] = list(failures)
    if skipped or note:
        out["note"] = skipped or note
    return out


# --- (a) forecasts are immutable -------------------------------------------------------------

def outcome_only_diff(base, head, label, require_single=False):
    """Failure strings unless base and head differ only on lines starting `- Outcome:`."""
    b, h = norm(base).split("\n"), norm(head).split("\n")
    fails = []
    if require_single:
        for tag, lines in (("base", b), ("head", h)):
            n = sum(1 for x in lines if x.startswith(OUTCOME))
            if n != 1:
                fails.append(f"{label}: expected exactly one '{OUTCOME}' line at {tag}, found {n}")
    if len(b) != len(h):
        fails.append(f"{label}: line count changed ({len(b)} -> {len(h)}); only the '{OUTCOME}' line may change")
        return fails
    bad = [i for i, (x, y) in enumerate(zip(b, h))
           if x != y and not (x.startswith(OUTCOME) and y.startswith(OUTCOME))]
    for i in bad[:3]:
        fails.append(f"{label}: line {i + 1} changed outside '{OUTCOME}': "
                     f"base '{_clip(b[i])}' != head '{_clip(h[i])}'")
    if len(bad) > 3:
        fails.append(f"{label}: {len(bad) - 3} more changed line(s)")
    return fails


def check_forecasts(changes, read_base, read_head):
    """changes: [(status A|M|D, path)] from `git diff --name-status --no-renames` (a rename shows as
    D + A). read_base/read_head(path) -> text or None."""
    fails = []
    for st, path in changes:
        if DEC_RE.match(path):
            if st == "A":
                continue
            if st == "D":
                fails.append(f"{path}: forecast deleted or renamed; decisions are immutable")
            elif st == "M":
                fails += outcome_only_diff(read_base(path), read_head(path), path, require_single=True)
            else:
                fails.append(f"{path}: unexpected change status {st}")
        elif path in APPEND_ONLY:
            if st == "D":
                fails.append(f"{path}: deleted; the file is append-only")
            elif st == "M":
                b, h = norm(read_base(path)), norm(read_head(path))
                if not h.startswith(b):
                    k = next((i for i, (x, y) in enumerate(zip(b.split("\n"), h.split("\n"))) if x != y), 0)
                    fails.append(f"{path}: not append-only; existing text changed near line {k + 1} "
                                 f"('{_clip(b.split(chr(10))[k] if k < len(b.split(chr(10))) else '')}')")
        elif path == LEGACY_LOG:
            if st == "D":
                fails.append(f"{path}: deleted; the legacy log is frozen")
            elif st == "M":
                fails += outcome_only_diff(read_base(path), read_head(path), path)
    return fails


# --- (b) run folders carry data, not code ----------------------------------------------------

def run_date(run):
    m = DATE_RE.match(run)
    return m.group(1) if m else None


def strict_run(run):
    d = run_date(run)
    return bool(d and d > STRICT_FROM)


def check_run_code(run, head_files, read_head, added):
    """head_files: repo paths under theses/<run>/ at head; added: paths added by the diff."""
    fails = []
    prefix = f"theses/{run}/"
    for p in head_files:
        if not p.endswith(".py"):
            continue
        rel = p[len(prefix):]
        if not rel.startswith("scratch/"):
            fails.append(f"{p}: .py file in a run folder dated after {STRICT_FROM}; "
                         "use tools/ or <run>/scratch/")
            continue
        src = read_head(p) or ""
        if "sys.path.insert(0," not in src:
            fails.append(f"{p}: scratch script must call sys.path.insert(0, \"tools\") and reuse tools/")
        if "yf.download(" in src:
            fails.append(f"{p}: scratch script must not call yf.download( (use common.yf_history)")
    for p in added:
        base = p.rsplit("/", 1)[-1]
        if base in RAW_DUMPS or any(fnmatch.fnmatch(base, g) for g in RAW_GLOBS):
            fails.append(f"{p}: raw broker dump must not be tracked")
    return fails


# --- (c) run-folder lint ---------------------------------------------------------------------

def _trunc(x, n=600):
    s = x if isinstance(x, str) else json.dumps(x, default=str)
    return s if len(s) <= n else s[: n - 3] + "..."


def interpret_lint(rc, obj, run):
    if not isinstance(obj, dict):
        return [f"{run}: verdicts lint produced no JSON (exit {rc})"]
    if obj.get("status") == "invalid" or "error" in obj:
        detail = {k: obj[k] for k in ("errors", "error") if k in obj}
        bad = {s: v["errors"] for s, v in (obj.get("seats") or {}).items() if v.get("status") == "invalid"}
        if bad:
            detail["invalid_seats"] = bad
        return [f"{run}: verdicts lint status={obj.get('status', 'error')}: {_trunc(detail)}"]
    return []


def interpret_provenance(rc, obj, run):
    if not isinstance(obj, dict):
        return [f"{run}: provenance_check produced no JSON (exit {rc})"]
    if rc != 0 or obj.get("ok") is False or "error" in obj:
        keep = {k: obj[k] for k in ("error", "error_note", "reason", "unsourced", "numbers_checked") if k in obj}
        return [f"{run}: provenance_check failed: {_trunc(keep or obj)}"]
    return []


def check_lint(run, run_dir, runner):
    """runner(argv) -> (returncode, stdout). Returns (failures, notes)."""
    notes = []
    if not os.path.isdir(os.path.join(run_dir, "reports")):
        return [], [f"{run}: no reports/ directory; lint skipped"]
    fails = []
    rc, out = runner(["tools/verdicts.py", "lint", run_dir])
    fails += interpret_lint(rc, _loads(out), run)
    thesis = os.path.join(run_dir, "THESIS.md")
    if os.path.isfile(thesis):
        rc, out = runner(["tools/provenance_check.py", thesis])
        fails += interpret_provenance(rc, _loads(out), run)
    else:
        notes.append(f"{run}: no THESIS.md; provenance skipped")
    return fails, notes


def _loads(s):
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return None


# --- git / subprocess layer ------------------------------------------------------------------

def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, encoding="utf-8",
                          errors="replace")


def resolve_base(repo, base, head):
    """Three-dot semantics: contents at the merge base."""
    r = _git(repo, "merge-base", base, head)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else base


def changed_files(repo, base, head):
    r = _git(repo, "diff", "--name-status", "--no-renames", f"{base}...{head}")
    if r.returncode != 0:
        raise RuntimeError(f"git diff {base}...{head}: {r.stderr.strip()[:200]}")
    out = []
    for ln in r.stdout.splitlines():
        parts = ln.split("\t")
        if len(parts) >= 2:
            out.append((parts[0][0], parts[-1]))
    return out


def git_text(repo, rev, path):
    r = _git(repo, "show", f"{rev}:{path}")
    return r.stdout if r.returncode == 0 else None


def ls_head(repo, head, prefix):
    r = _git(repo, "ls-tree", "-r", "--name-only", head, "--", prefix)
    return [x for x in r.stdout.splitlines() if x] if r.returncode == 0 else []


def make_runner(repo):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    def run(argv):
        argv = [os.path.join(ROOT, argv[0]), *argv[1:]]
        r = subprocess.run([sys.executable, *argv], cwd=repo, capture_output=True,
                           encoding="utf-8", errors="replace", env=env)
        return r.returncode, r.stdout
    return run


def run_checks(repo, base, head, runner=None):
    runner = runner or make_runner(repo)
    mb = resolve_base(repo, base, head)
    changes = changed_files(repo, base, head)
    read_base = lambda p: git_text(repo, mb, p)      # noqa: E731
    read_head = lambda p: git_text(repo, head, p)    # noqa: E731
    checks = []

    checks.append(_check("forecasts_immutable", check_forecasts(changes, read_base, read_head)))

    runs = sorted({m.group(1) for _s, p in changes if (m := RUN_RE.match(p))})
    code_fails, code_notes, lint_fails, lint_notes = [], [], [], []
    for run in runs:
        if not strict_run(run):
            code_notes.append(f"{run}: skipped (before cutoff)")
            lint_notes.append(f"{run}: skipped (before cutoff)")
            continue
        prefix = f"theses/{run}/"
        head_files = ls_head(repo, head, prefix)
        added = [p for s, p in changes if s == "A" and p.startswith(prefix)]
        code_fails += check_run_code(run, head_files, read_head, added)
        run_dir = os.path.join(repo, "theses", run)
        if head_files and os.path.isdir(run_dir):
            f, n = check_lint(run, run_dir, runner)
            lint_fails += f
            lint_notes += n
        else:
            lint_notes.append(f"{run}: not present at head; lint skipped")
    checks.append(_check("run_folder_data_only", code_fails, note="; ".join(code_notes) or None))
    checks.append(_check("run_folder_lint", lint_fails, note="; ".join(lint_notes) or None))

    dec_touched = any(p.startswith("decisions/") or p == LEGACY_LOG for _s, p in changes)
    if dec_touched:
        rc, out = runner(["tools/decision_log.py", "check",
                          "--dir", os.path.join(repo, "decisions"),
                          "--log", os.path.join(repo, LEGACY_LOG)])
        obj = _loads(out)
        fails = []
        if not isinstance(obj, dict):
            fails.append(f"decision_log check produced no JSON (exit {rc})")
        elif rc != 0 or obj.get("ok") is False:
            errs = obj.get("errors") or obj.get("error") or "unknown"
            fails.append(f"decision_log check failed: {_trunc(errs, 800)}")
        checks.append(_check("decision_log_form", fails))
    else:
        checks.append(_check("decision_log_form", [], skipped="decisions/ not touched"))
    return checks


def build_report(checks):
    failures = [f"{c['name']}: {m}" for c in checks for m in c.get("failures", [])]
    return {"ok": not failures, "checks": checks, "failures": failures}


def main(argv=None):
    ap = argparse.ArgumentParser(description="PR contract check (offline).")
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--repo", default=os.getcwd(), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    try:
        rep = build_report(run_checks(a.repo, a.base, a.head))
    except (RuntimeError, OSError) as exc:
        rep = {"ok": False, "checks": [], "failures": [f"contract_check error: {exc}"]}
    print(json.dumps(rep, indent=2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
