"""PR contract check: forecasts stay immutable, run folders carry data not code, runs lint clean.

Decisions in decisions/DEC-*.md are pre-registered forecasts that the scorecard grades later, so
the only edit a merged forecast may ever receive is to add or rewrite its one `- Outcome:` line
(written by `tools/decision_review.py close`). This check enforces that on every PR, together with a few
neighbouring rules that otherwise live only in prose:

  a. forecasts immutable  decisions/DEC-*.md added-only, or modified on the `- Outcome:` line only;
                          decisions/LESSONS.md and LESSON_EVENTS.md append-only; DECISION_LOG.md
                          `- Outcome:` lines only, except that an entry with no `- Outcome:` line
                          may gain one and a `### DEC-NNN` heading with nothing under it may go.
  b. data, not code       run folders dated after STRICT_FROM hold no *.py (except scratch/, which
                          must `sys.path.insert(0,` and never `yf.download(`) and no raw broker dumps.
  c. run-folder lint      `tools/verdicts.py lint` and `tools/provenance_check.py` on touched runs.
  d. decision log form    `tools/decision_log.py check` whenever decisions/ changed.
  e. decision from data   a run dated after decision_entry.DATA_FROM states its decision in decision.json, and its
                          new entry is exactly what scripts/finish_run.py generates from it.

(c), (d) and (e) read a copy of the head commit, not the working tree: an ignored or untracked file on
someone's disk can never make a run pass here and fail in CI.

Pure functions take injected data; the git / subprocess layer is thin. Offline: no network.

Usage:  python scripts/contract_check.py [--base origin/main] [--head HEAD]
Exit code: 0 ok, 1 any failure.
"""
import argparse
import difflib
import fnmatch
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

STRICT_FROM = "2026-11-12"          # run folders dated strictly after this are held to (b) and (c)
RUN_RE = re.compile(r"^theses/([A-Za-z0-9._-]+)/")
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
DEC_RE = re.compile(r"^decisions/DEC-[^/]*\.md$")
RUN_LINK = re.compile(r"(?m)^- Link:.*?theses/([A-Za-z0-9._-]+)/")
NOT_A_CALL = re.compile(r"(?m)^### .*\((?:theme|process|risk)\)\s*$")
DATA_FROM = "2026-12-23"            # same value as tools/decision_entry.py DATA_FROM (tested)
LESSONS = "decisions/LESSONS.md"
LESSON_EVENTS = "decisions/LESSON_EVENTS.md"
APPEND_ONLY = (LESSONS, LESSON_EVENTS)
LEGACY_LOG = "DECISION_LOG.md"
LEGACY_HEAD = re.compile(r"^### DEC-\d+(?![\d-])")   # same form as tools/decision_review.py _LEGACY_HEAD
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

def outcome_only_diff(base, head, label):
    """Allow inserting a missing Outcome or rewriting the existing one in place, with no other changes."""
    b, h = norm(base).split("\n"), norm(head).split("\n")
    bi = [i for i, x in enumerate(b) if x.startswith(OUTCOME)]
    hi = [i for i, x in enumerate(h) if x.startswith(OUTCOME)]
    if len(bi) > 1 or len(hi) != 1:
        return [f"{label}: expected at most one '{OUTCOME}' line at base and exactly one at head, "
                f"found {len(bi)} and {len(hi)}"]
    if not bi:
        h.pop(hi[0])
    fails = []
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


def _legacy_entry_at(lines, i):
    """(start, end) of the `### DEC-NNN` entry holding line i, or None: an entry runs from its heading to the
    line before the next `### ` or `## ` heading, the bounds tools/decision_review.py close-legacy reads."""
    start = next((k for k in range(min(i, len(lines) - 1), -1, -1) if lines[k].startswith(("### ", "## "))), None)
    if start is None or not LEGACY_HEAD.match(lines[start]):
        return None
    end = next((k for k in range(start + 1, len(lines)) if lines[k].startswith(("### ", "## "))), len(lines))
    return start, end


def legacy_log_diff(base, head, label):
    """Failure strings unless head differs from base only by edits the frozen legacy log allows: a
    rewritten `- Outcome:` line, one `- Outcome:` line added to an entry that has none, or a `### DEC-NNN`
    heading removed when only blank lines sit under it. Lines are aligned with difflib, so an added or
    removed line does not shift every later line into a mismatch."""
    b, h = norm(base).split("\n"), norm(head).split("\n")
    fails, gained = [], set()
    ops = difflib.SequenceMatcher(None, b, h, autojunk=False).get_opcodes()
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            continue
        old, new = b[i1:i2], h[j1:j2]
        if len(old) == len(new) and all(x.startswith(OUTCOME) and y.startswith(OUTCOME) for x, y in zip(old, new)):
            continue
        if not old and all(y.startswith(OUTCOME) for y in new):
            # an insertion before base line i1 extends the entry holding line i1 - 1
            entry = _legacy_entry_at(b, i1 - 1) if i1 else None
            if entry is None:
                fails.append(f"{label}: line {j1 + 1} adds an '{OUTCOME}' line outside a legacy entry")
            elif len(new) > 1 or entry in gained or any(x.startswith(OUTCOME) for x in b[entry[0]:entry[1]]):
                fails.append(f"{label}: line {j1 + 1} adds a second '{OUTCOME}' line to '{_clip(b[entry[0]], 40)}'")
            else:
                gained.add(entry)
            continue
        if not new:
            heads = [k for k in range(i1, i2) if LEGACY_HEAD.match(b[k])]
            if len(heads) == 1 and all(not b[k].strip() for k in range(i1, i2) if k != heads[0]):
                start, end = _legacy_entry_at(b, heads[0])
                body = b[start + 1:end]
                # the blanks removed may sit just above the heading; never more than the entry's own
                if all(not x.strip() for x in body) and i2 - i1 - 1 <= len(body):
                    continue
        at, was, now = (i1, old[0], new[0] if new else "") if old else (j1, "", new[0])
        fails.append(f"{label}: line {at + 1} changed outside '{OUTCOME}': base '{_clip(was)}' != head '{_clip(now)}'")
    if len(fails) > 3:
        fails = fails[:3] + [f"{label}: {len(fails) - 3} more changed block(s)"]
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
                fails += outcome_only_diff(read_base(path), read_head(path), path)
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
                fails += legacy_log_diff(read_base(path), read_head(path), path)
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
        return [f"{run}: verdicts lint status={obj.get('status', 'error')}: {_trunc(detail, 6000)}"]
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


# --- (e) decision entries come from data -------------------------------------------------------

def check_decision_data(changes, read_head, export, runner):
    """A new thesis or trade entry linked to a run dated after DATA_FROM, or a change to such a run's decision.json,
    must verify. Theme, process and risk entries are logged by hand with `decision_log.py new`."""
    runs, fails = {}, []
    for st, p in changes:
        if st == "A" and DEC_RE.match(p):
            text = read_head(p) or ""
            m = RUN_LINK.search(text)
            if m and not NOT_A_CALL.search(text):
                runs.setdefault(m.group(1), []).append(p)
        elif st != "D" and p.endswith("/decision.json") and p.count("/") == 2 and (m := RUN_RE.match(p)):
            runs.setdefault(m.group(1), [])
    for run in sorted(runs):
        if (run_date(run) or "") <= DATA_FROM:
            continue
        rc, out = runner(["tools/decision_entry.py", "verify", os.path.join(export, "theses", run),
                          "--dir", os.path.join(export, "decisions")])
        obj = _loads(out)
        if not isinstance(obj, dict):
            fails.append(f"{run}: decision_entry verify produced no JSON (exit {rc})")
        elif rc != 0 or not obj.get("ok"):
            fails.append(f"{run}: {_trunc(obj.get('errors') or obj.get('error') or obj, 1200)}")
        else:
            fails += [f"{p}: not generated from {run}/decision.json; delete it" for p in runs[run]
                      if p[len("decisions/"):-len(".md")] not in (obj.get("ids") or [])]
    return fails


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


def export_head(repo, head, paths, dest):
    """Write `paths` as they are in the commit `head` under dest. Paths absent from the commit are skipped."""
    have = [p for p in paths if _git(repo, "cat-file", "-e", f"{head}:{p}").returncode == 0]
    if not have:
        return
    r = subprocess.run(["git", "-c", "core.autocrlf=false", "archive", "--format=tar", head, "--", *have],
                       cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError(f"git archive {head}: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:
            tar.extractall(dest)


def make_runner(repo):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    def run(argv):
        argv = [os.path.join(ROOT, argv[0]), *argv[1:]]
        r = subprocess.run([sys.executable, *argv], cwd=repo, capture_output=True,
                           encoding="utf-8", errors="replace", env=env)
        return r.returncode, r.stdout
    return run


def run_checks(repo, base, head, runner=None):
    """Every check on base...head. The tools that read files get a copy of the head commit (see the module docstring)."""
    changes = changed_files(repo, base, head)
    runs = sorted({m.group(1) for _s, p in changes if (m := RUN_RE.match(p))})
    linked = {m.group(1) for s, p in changes if s == "A" and DEC_RE.match(p)
              and (m := RUN_LINK.search(git_text(repo, head, p) or ""))}
    with tempfile.TemporaryDirectory(prefix="contract-") as tmp:
        tmp = os.path.realpath(tmp)
        export_head(repo, head, ["decisions", LEGACY_LOG, *(f"theses/{r}" for r in {*runs, *linked} if strict_run(r))], tmp)
        real = runner or make_runner(tmp)

        def on_export(argv):
            rc, out = real(argv)
            return rc, (out or "").replace(tmp + os.sep, "")   # messages name repo paths, not the copy
        return _run_checks(repo, base, head, changes, runs, on_export, tmp)


def _run_checks(repo, base, head, changes, runs, runner, export):
    mb = resolve_base(repo, base, head)
    read_base = lambda p: git_text(repo, mb, p)      # noqa: E731
    read_head = lambda p: git_text(repo, head, p)    # noqa: E731
    checks = []

    checks.append(_check("forecasts_immutable", check_forecasts(changes, read_base, read_head)))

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
        run_dir = os.path.join(export, "theses", run)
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
                          "--dir", os.path.join(export, "decisions"),
                          "--log", os.path.join(export, LEGACY_LOG)])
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
    checks.append(_check("decision_from_data", check_decision_data(changes, read_head, export, runner)))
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
