"""Finish a committee run: the one way a run's decision reaches decisions/.

  tools/py scripts/finish_run.py theses/<run> [--base origin/main]
  tools/py scripts/finish_run.py --changed    every run whose decision.json the branch adds or changes (CI)

For each run it
  1. checks <run>/decision.json and lists every problem by field;
  2. builds run_manifest.json from its `run` block when the scaffold did not create one, writes
     verdicts.json from the seat reports, and models.json when it is missing or wrong;
  3. writes decisions/<id>.md from the data (ids are allocated once and kept in the manifest);
  4. runs scripts/contract_check.py, the check CI runs, on a commit object holding HEAD plus this
     run as git would track it, so an ignored or untracked file cannot make it pass here and fail there.

An entry already on the base branch is a pre-registered forecast: it is never rewritten.
Nothing is staged, committed or pushed; the JSON output lists the files to commit.
.github/workflows/finish-run.yml runs the same command for hosts that have no checkout.
Exit code: 0 ok, 1 something to fix.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in ("tools", "scripts"):
    sys.path.insert(0, os.path.join(ROOT, _p))
import contract_check as cc  # noqa: E402
import decision_entry as de  # noqa: E402
import decision_log as dl  # noqa: E402
import models  # noqa: E402
import roster  # noqa: E402
import run_scaffold  # noqa: E402
import verdicts  # noqa: E402

RUN_NAME = re.compile(r"[A-Za-z0-9._-]+")


def _write_json(path, obj):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2)
        fh.write("\n")


def ensure_manifest(run_dir, data):
    """run_manifest.json from the scaffold, or built from decision.json's `run` block. True when built."""
    if verdicts._load_manifest(run_dir) is not None:
        return False
    if os.path.isfile(os.path.join(run_dir, "run_manifest.json")):
        raise de.DataError(["run_manifest.json was not written by the scaffold: delete it and put its facts in the "
                            "`run` block of decision.json"])
    spec = data.get("run")
    if not isinstance(spec, dict):
        raise de.DataError(["run: no run_manifest.json and no `run` block (see config/decision.example.json)"])
    spec = {k: v for k, v in spec.items() if not k.startswith("_")}
    bad = [f"run.{k}: unknown field" for k in sorted(set(spec) - set(de.RUN_KEYS))]
    bad += [f"run.{k}: needs text" for k in de.RUN_KEYS if k not in ("roster", "preset") and not isinstance(spec.get(k), str)]
    if spec.get("mode") not in ("committee", "simulated"):
        bad.append(f"run.mode: needs committee or simulated, got {spec.get('mode')!r}")
    if spec.get("profile") not in ("quick", "standard", "deep"):
        bad.append(f"run.profile: needs quick, standard or deep, got {spec.get('profile')!r}")
    if spec.get("platform") not in models.platform_ids():
        bad.append(f"run.platform: needs one of {', '.join(models.platform_ids())}, got {spec.get('platform')!r}")
    groups = spec.get("roster") if isinstance(spec.get("roster"), dict) else {}
    groups = {g: groups.get(g) for g in ("voting", "overlays", "redteam")}
    for g, seats in groups.items():
        if not isinstance(seats, list) or not all(isinstance(s, str) for s in seats):
            bad.append(f"run.roster.{g}: needs a list of seat names")
        else:
            bad += [f"run.roster.{g}: unknown seat {s!r}" for s in seats if not roster.seat_model(s)]
    if groups["voting"] == []:
        bad.append("run.roster.voting: needs at least one seat")
    name = os.path.basename(os.path.normpath(run_dir))
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})-(.+)", name)
    if not m:
        bad.append(f"run folder {name!r} is not <YYYY-MM-DD>-<ID>")
    if bad:
        raise de.DataError(bad)
    rows = de.entries(data)
    symbol = str(rows[0].get("ticker")) if len(rows) == 1 else m.group(2)
    try:
        run_scaffold.scaffold(m.group(2), run_date=m.group(1), request_type=spec["request_type"], profile=spec["profile"],
                              mode=spec["mode"], symbol=symbol, reuse=True,
                              root=os.path.dirname(os.path.abspath(run_dir)), model=spec["model"], source=spec["source"],
                              platform=spec["platform"], preset=spec.get("preset"))
    except ValueError as e:
        raise de.DataError([f"run: {e}"]) from None
    path = os.path.join(run_dir, "run_manifest.json")
    man = models._manifest(run_dir)
    man["roster"].update(groups)
    man["roster"]["models"] = {s: roster.seat_model(s) for g in groups.values() for s in g}
    man["built_from"] = de.FILE
    _write_json(path, man)
    models.apply_run(run_dir, write=True)     # planned model per seat
    return True


def _norm(text):
    return None if text is None else text.replace("\r\n", "\n")


def finish(repo, run, base):
    """Write the run's generated files. -> ([ids], [repo-relative paths written]). Raises DataError."""
    run_dir = os.path.join(repo, "theses", run)
    data = de.load(run_dir)
    problems, kws = [], []
    try:
        kws = de.all_fields(data)
    except de.DataError as e:
        problems += e.problems
    written = []
    try:
        built = ensure_manifest(run_dir, data)
    except de.DataError as e:
        raise de.DataError(problems + e.problems) from None
    if problems:
        raise de.DataError(problems)
    if built:
        written += ["run_manifest.json", "models.json"]

    tally = json.loads(json.dumps(verdicts.tally_run(run_dir)))
    vpath = os.path.join(run_dir, "verdicts.json")
    old = None
    if os.path.isfile(vpath):
        with open(vpath, encoding="utf-8") as fh:
            old = cc._loads(fh.read())
    if old != tally:
        _write_json(vpath, tally)
        written.append("verdicts.json")
    if models.check_log(run_dir)[0] and models.refresh(run_dir):
        written.append("models.json")

    man, ddir = models._manifest(run_dir), os.path.join(repo, "decisions")
    dec_ids, texts, used = [], [], set()
    for dec_id, kw in zip(de.ids(man, kws), kws, strict=True):
        if not dec_id:
            dec_id = dl.next_id(ddir, used)
        used.add(dec_id)
        dec_ids.append(dec_id)
        texts.append(de.build(run_dir, dec_id, kw))      # every entry must build before any is written
    todo = [t for t in (_entry_to_write(repo, base, run, d, text) for d, text in zip(dec_ids, texts, strict=True)) if t]
    os.makedirs(ddir, exist_ok=True)
    for rel, text in todo:
        with open(os.path.join(repo, rel), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        written.append(rel)
    keep = {"dec_id": dec_ids[0]}
    if len(kws) > 1:
        keep["dec_ids"] = {kw["ticker"]: d for kw, d in zip(kws, dec_ids, strict=True)}
    if any(man.get(k) != v for k, v in keep.items()):
        man.update(keep)
        _write_json(os.path.join(run_dir, "run_manifest.json"), man)
        written.append("run_manifest.json")
    return dec_ids, sorted({w if w.startswith("decisions/") else f"theses/{run}/{w}" for w in written})


def _entry_to_write(repo, base, run, dec_id, text):
    """(path, text) when the entry on disk must change, else None. A merged entry never may."""
    rel = f"decisions/{dec_id}.md"
    path = os.path.join(repo, rel)
    merged = _norm(cc.git_text(repo, cc.resolve_base(repo, base, "HEAD"), rel)) or _norm(cc.git_text(repo, base, rel))
    if merged is not None:
        if de.frozen_part(merged) != de.frozen_part(text):
            raise de.DataError([f"{rel} is already merged and cannot change. Undo the edit to {de.FILE}, or log the new "
                                "view as a new run"])
        return None
    if not os.path.isfile(path):
        return rel, text
    with open(path, encoding="utf-8") as fh:
        have = fh.read()
    if f"theses/{run}/" not in have:
        raise de.DataError([f"run_manifest.json names {dec_id}, which belongs to another run"])
    return None if have == text else (rel, text)


def snapshot(repo, paths):
    """A commit object with HEAD plus `paths` as `git add` would take them. Touches no branch, and uses its own
    index file, so what the user has staged is left alone."""
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"), GIT_AUTHOR_NAME="finish-run",
                   GIT_AUTHOR_EMAIL="finish-run@localhost", GIT_COMMITTER_NAME="finish-run",
                   GIT_COMMITTER_EMAIL="finish-run@localhost")

        def git(*args):
            r = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, encoding="utf-8", errors="replace")
            if r.returncode != 0:
                raise RuntimeError(f"git {args[0]}: {r.stderr.strip()[:300]}")
            return r.stdout.strip()

        git("read-tree", "HEAD")
        git("add", "-A", "--", *paths)
        return git("commit-tree", git("write-tree"), "-p", "HEAD", "-m", "finish_run snapshot")


def changed_runs(repo, base):
    out = set()
    for status, p in cc.changed_files(repo, base, "HEAD"):
        m = re.fullmatch(r"theses/([^/]+)/decision\.json", p)
        if m and status != "D" and RUN_NAME.fullmatch(m.group(1)):
            out.add(m.group(1))
    return sorted(out)


def run_all(repo, runs, base):
    rep = {"ok": True, "runs": {}, "commit": []}
    done = []
    for run in runs:
        try:
            dec_ids, written = finish(repo, run, base)
            rep["runs"][run] = {"dec_ids": dec_ids, "written": written}
            rep["commit"] += [f"theses/{run}", *(f"decisions/{d}.md" for d in dec_ids)]
            done.append(run)
        except (de.DataError, ValueError, OSError) as e:
            rep["ok"] = False
            rep["runs"][run] = {"errors": e.problems if isinstance(e, de.DataError) else [f"{type(e).__name__}: {e}"]}
    if done:
        check = cc.build_report(cc.run_checks(repo, base, snapshot(repo, rep["commit"])))
        rep["contract"] = {"ok": check["ok"], "failures": check["failures"]}
        rep["ok"] = rep["ok"] and check["ok"]
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir", nargs="?")
    ap.add_argument("--changed", action="store_true")
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--repo", default=ROOT, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if bool(a.run_dir) == a.changed:
        ap.error("give one run folder, or --changed")
    try:
        if a.changed:
            runs = changed_runs(a.repo, a.base)
        else:
            run = os.path.basename(os.path.normpath(a.run_dir))
            if not RUN_NAME.fullmatch(run) or not os.path.isdir(os.path.join(a.repo, "theses", run)):
                ap.error(f"no run folder theses/{run}")
            runs = [run]
        rep = run_all(a.repo, runs, a.base)
    except RuntimeError as e:
        rep = {"ok": False, "error": str(e)}
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
