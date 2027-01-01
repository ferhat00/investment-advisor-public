"""Shared data-pack runner: builds theses/<date>-<ID>/ from a declarative recipe.

Promotes the per-run `_run_pack.py` scripts (ENR/CRWV/CBRS) into one tool. The job table
lives in tools/pack_recipes.py; this module only executes it.

CLI:
  python tools/run_pack.py <TICKER> <outdir> --type single-equity|macro|fund|bond-credit|portfolio-action
         [--peers A,B,C] [--book PATH] [--only label,label] [--skip label,label]
         [--resume] [--workers 4] [--dry-run]

Each job runs as `sys.executable <tool> ...` with cwd = repo root. stdout becomes the job's
output file (or one key of a merged file); stderr goes to <outdir>/logs/<label>.err only when
non-empty. Writes <outdir>/pack_manifest.json (schema 1, repo/outdir-relative paths only).
Exit 0 unless a NON-optional job failed or timed out. Progress goes to stderr; the final
stdout is the summary JSON (the planned manifest under --dry-run).

Statuses: ok | empty (valid JSON with no data in it: every field null or empty) |
degraded (exit 0 but empty/non-JSON stdout, the tool's own status says so, or a top-level non-empty
errors/warnings/build_errors/gap) | failed (non-zero exit, or top-level "error") | timeout |
skipped (unmet need, --skip, --only, or --resume with the output already present) | planned.
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard, parse_list, risk_free  # noqa: E402
import pack_recipes  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 1
STATUSES = ("ok", "degraded", "empty", "failed", "timeout", "skipped")
WARN_KEYS = ("errors", "warnings", "build_errors", "gap", "gaps", "errs")
_MAX_ERR = 300


# ----------------------------------------------------------------------------- helpers

def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _disp(p, root):
    """Path for display/manifest: relative to the repo root (posix) when inside it, else
    just the final component -- never an absolute host path."""
    try:
        return Path(p).resolve().relative_to(Path(root).resolve()).as_posix() or "."
    except (ValueError, OSError):
        return Path(str(p)).name


_ABS_WIN = re.compile(r"[A-Za-z]:[\\/][^\s\"',;)\]]*")
_ABS_POSIX = re.compile(r"(?<![\w.])/(?:home|Users|tmp|var|root|mnt|opt|private)/[^\s\"',;)\]]*")


def _scrub(text, root, outdir):
    """Shorten + strip absolute host paths from free text (error/warning strings)."""
    s = str(text)
    for abs_p, rep in ((str(Path(outdir).resolve()), _disp(outdir, root)),
                       (str(Path(root).resolve()), ".")):
        for variant in {abs_p, abs_p.replace("\\", "/")}:
            s = s.replace(variant, rep)
    s = _ABS_WIN.sub("<path>", s)
    s = _ABS_POSIX.sub("<path>", s)
    s = " ".join(s.split())
    return s[:_MAX_ERR]


def _sub(argv, ctx):
    """Substitute {placeholders}; tokens that end up empty are dropped."""
    out = []
    for tok in argv:
        for k, v in ctx.items():
            tok = tok.replace("{" + k + "}", v)
        if tok != "":
            out.append(tok)
    return out


def _parse_json(text):
    try:
        return True, json.loads(text)
    except (ValueError, TypeError):
        return False, None


def _warnings_of(obj, root, outdir):
    """Up to 5 short strings from top-level non-empty errors/warnings/build_errors/gap."""
    if not isinstance(obj, dict):
        return []
    out = []
    for k in WARN_KEYS:
        v = obj.get(k)
        if not v:
            continue
        items = v if isinstance(v, (list, tuple)) else [v]
        if isinstance(v, dict):
            items = [f"{kk}: {vv}" for kk, vv in v.items()]
        for it in items:
            out.append(_scrub(f"{k}: {it}", root, outdir)[:200])
            if len(out) >= 5:
                return out
    return out


def classify(rc, stdout, stderr, expect_json, root, outdir):
    """-> (status, error, warnings, parsed). Pure function of a finished process."""
    ok_json, obj = _parse_json(stdout.strip()) if stdout.strip() else (False, None)
    if rc != 0:
        err = None
        if ok_json and isinstance(obj, dict) and obj.get("error"):
            err = str(obj["error"])
        if not err:
            err = stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {rc}"
        return "failed", _scrub(err, root, outdir), [], obj if ok_json else None
    if ok_json and isinstance(obj, dict) and obj.get("error") not in (None, ""):
        return "failed", _scrub(obj["error"], root, outdir), _warnings_of(obj, root, outdir), obj
    if expect_json and not ok_json:
        return "degraded", ("empty stdout" if not stdout.strip() else "non-JSON stdout"), [], None
    warns = _warnings_of(obj, root, outdir) if ok_json else []
    if ok_json and isinstance(obj, dict) and str(obj.get("status", "")).lower() in ("degraded", "empty"):
        return obj["status"].lower(), None, warns or ["tool reported status " + obj["status"]], obj
    if ok_json and is_empty_payload(obj):
        return "empty", "no data in the output (every field null or empty)", warns, obj
    return ("degraded" if warns else "ok"), None, warns, obj if ok_json else None


_IDENTITY_KEYS = frozenset({"ticker", "tickers", "symbol", "as_of", "asof", "source", "tool", "note", "notes",
                            "status", "peers_csv", "schema", "base_currency", "caveats", "method"} | set(WARN_KEYS))


def is_empty_payload(obj):
    """True when a JSON output carries no data: {} / [], or a dict whose every non-identity value
    is null / '' / [] / {}. Exit 0 with nothing inside is not a success."""
    def blank(v):
        return v is None or (isinstance(v, (str, list, dict, tuple)) and len(v) == 0)
    if isinstance(obj, (list, tuple)):
        return len(obj) == 0
    if not isinstance(obj, dict):
        return False
    body = {k: v for k, v in obj.items() if k not in _IDENTITY_KEYS}
    return all(blank(v) for v in body.values())


def _needs_unmet(job, peers, book, outdir):
    for need in job.needs:
        if need == "peers":
            if not peers:
                return "needs peers (--peers not given)"
        elif need == "book":
            if not book:
                return "needs book (--book not given)"
            if not Path(book).exists():
                return "needs book (--book file not found)"
        elif need.startswith("file:"):
            f = Path(outdir) / need[5:]
            if not (f.exists() and f.stat().st_size > 0):
                return f"needs file {need[5:]} (not present in run folder)"
        else:
            return f"unknown need '{need}'"
    return None


def _good_member(v):
    return v is not None and not (isinstance(v, dict) and len(v) == 1
                                  and ("error" in v or "skipped" in v))


def _read_merged(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


# ----------------------------------------------------------------------------- execution

def _spawn(job, argv, root, outdir, expect_json):
    """Run one job. -> dict(status,exit_code,duration_s,error,warnings,parsed,stdout,stderr)."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    t0 = time.monotonic()
    base = {"stdout": "", "stderr": "", "parsed": None, "warnings": [], "error": None,
            "exit_code": None}
    try:
        proc = subprocess.run([sys.executable] + argv, cwd=str(root), capture_output=True,
                              timeout=job.timeout, env=env)
    except subprocess.TimeoutExpired as e:
        err = (e.stderr or b"").decode("utf-8", errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return dict(base, status="timeout", stderr=err, error=f"timeout after {job.timeout}s",
                    duration_s=round(time.monotonic() - t0, 2))
    except OSError as e:
        return dict(base, status="failed", error=_scrub(f"spawn failed: {e}", root, outdir),
                    duration_s=round(time.monotonic() - t0, 2))
    out = (proc.stdout or b"").decode("utf-8", errors="replace")
    err = (proc.stderr or b"").decode("utf-8", errors="replace")
    status, error, warns, parsed = classify(proc.returncode, out, err, expect_json, root, outdir)
    return dict(base, status=status, exit_code=proc.returncode, error=error, warnings=warns,
                parsed=parsed, stdout=out, stderr=err, duration_s=round(time.monotonic() - t0, 2))


def _write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def run_pack(ticker, outdir, request_type, peers="", book=None, only=None, skip=None, allow_stale=False,
             resume=False, workers=4, dry_run=False, jobs=None, root=ROOT, rf_fn=None, strict=False):
    """Build (or plan) a data pack. -> (manifest dict, exit_code). `jobs` overrides the
    recipe (tests); `root` is the cwd/relative base for tool paths and displayed paths."""
    root = Path(root)
    outdir = Path(outdir)
    jobs = list(jobs) if jobs is not None else pack_recipes.recipe(request_type)
    labels = [j.label for j in jobs]
    only, skip = list(only or []), list(skip or [])
    bad = [x for x in only + skip if x not in labels]
    if bad:
        raise ValueError(f"unknown job label(s): {', '.join(bad)} (see --dry-run for the plan)")
    peers_s = ",".join(parse_list(peers))
    book_exec = str(Path(book).resolve()) if book else ""

    exec_ctx = {"ticker": ticker, "outdir": str(outdir.resolve()), "peers": peers_s, "book": book_exec}
    disp_ctx = {"ticker": ticker, "outdir": _disp(outdir, root), "peers": peers_s,
                "book": _disp(book, root) if book else ""}
    outdir_abs = outdir.resolve()

    # ---- plan: decide skipped vs runnable (no I/O side effects) ----
    prior_merged = {}
    plan = []   # (job, argv_exec, argv_disp, skip_reason|None)
    for j in jobs:
        reason = None
        if only and j.label not in only:
            reason = "not selected by --only"
        elif j.label in skip:
            reason = "skipped by --skip"
        else:
            reason = _needs_unmet(j, peers_s, book, outdir_abs)
        if reason is None and resume:
            if j.merge_into:
                m = prior_merged.setdefault(j.merge_into, _read_merged(outdir_abs / j.merge_into))
                if _good_member(m.get(j.merge_key or j.label)):
                    reason = f"resume: {j.merge_into} already holds {j.merge_key or j.label}"
            elif j.out:
                f = outdir_abs / j.out
                if f.exists() and f.stat().st_size > 0:
                    reason = f"resume: {j.out} already present"
        dctx = dict(disp_ctx)
        for need in ("peers", "book"):          # unmet needs stay visible as {placeholders}
            if need in j.needs and not dctx[need]:
                dctx[need] = "{" + need + "}"
        plan.append((j, _sub(j.argv, exec_ctx), _sub(j.argv, dctx), reason))

    started = _now()
    results = {}   # label -> result dict

    def _record(j, argv_disp, res):
        rec = {"job": j.label, "argv": argv_disp, "status": res["status"],
               "exit_code": res.get("exit_code"), "duration_s": res.get("duration_s", 0.0),
               "output": res.get("output"), "error": res.get("error"),
               "warnings": res.get("warnings", [])}
        return rec

    if dry_run:
        recs = []
        for j, _, argv_d, reason in plan:
            if reason:
                res = {"status": "skipped", "error": reason,
                       "output": j.merge_into or j.out if reason.startswith("resume") else None}
            else:
                res = {"status": "planned", "output": j.merge_into or j.out}
            recs.append(_record(j, argv_d, res))
        manifest = _manifest(ticker, request_type, started, started,
                             {"value": None, "source": "not resolved (dry-run)"}, recs, dry=True)
        return manifest, 0

    outdir.mkdir(parents=True, exist_ok=True)
    rf_fn = rf_fn or risk_free
    try:
        rf_v, rf_src = rf_fn("3m")
    except Exception:
        rf_v, rf_src = 0.04, "fallback:0.04"

    runnable = [(j, a, d) for j, a, d, r in plan if r is None]

    def _work(item):
        j, argv_exec, argv_disp = item
        expect_json = bool(j.out or j.merge_into) and not j.writes_own_files
        print(f"[RUN ] {j.label}: {' '.join(argv_disp)}", file=sys.stderr, flush=True)
        res = _spawn(j, argv_exec, root, outdir_abs, expect_json)
        res["output"] = None
        if res["stderr"].strip():
            _write_text(outdir_abs / "logs" / f"{j.label}.err", res["stderr"])
        if j.writes_own_files:
            if j.out and res["status"] in ("ok", "degraded", "empty"):
                f = outdir_abs / j.out
                if f.exists() and f.stat().st_size > 0:
                    res["output"] = j.out
                else:
                    res["status"] = "degraded"
                    res["error"] = res["error"] or f"expected output {j.out} not written"
        elif j.out and res["status"] in ("ok", "degraded", "empty") and res["parsed"] is not None:
            _write_text(outdir_abs / j.out, res["stdout"].strip() + "\n")
            res["output"] = j.out
        elif j.merge_into and res["status"] in ("ok", "degraded", "empty"):
            res["output"] = j.merge_into
        print(f"[{res['status'].upper():8s}] {j.label} ({res['duration_s']}s)", file=sys.stderr, flush=True)
        return j.label, res

    with cf.ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        for label, res in ex.map(_work, runnable):
            results[label] = res

    # ---- merge groups: write each merged file once, after all members finished ----
    groups = {}
    for j, _, _, _ in plan:
        if j.merge_into:
            groups.setdefault(j.merge_into, []).append(j)
    partial = bool(resume or only or skip)
    skip_reason = {j.label: r for j, _, _, r in plan}
    for fname, members in groups.items():
        merged = dict(_read_merged(outdir_abs / fname)) if partial else {}
        wrote_any = False
        for j in members:
            key = j.merge_key or j.label
            res = results.get(j.label)
            if res is None:                                  # skipped
                if key not in merged or not partial:
                    merged[key] = {"skipped": skip_reason[j.label]}
                continue
            if res["status"] in ("ok", "degraded", "empty"):
                merged[key] = res["parsed"] if res["parsed"] is not None else {"error": res["error"]}
                wrote_any = True
            else:
                merged[key] = {"error": res["error"]}
        if any(j.argv and any("{book}" in t for t in j.argv) for j in members) and book:
            merged["_book"] = disp_ctx["book"]
        if wrote_any or (partial and (outdir_abs / fname).exists()):
            _write_text(outdir_abs / fname, json.dumps(merged, indent=2, default=str) + "\n")

    # ---- assemble manifest (recipe order) ----
    recs = []
    for j, _, argv_d, reason in plan:
        if reason:
            out = (j.merge_into or j.out) if reason.startswith("resume") else None
            res = {"status": "skipped", "error": reason, "output": out}
        else:
            res = results[j.label]
        recs.append(_record(j, argv_d, res))
    finished = _now()
    started_orig = started
    prior = _read_prior_manifest(outdir_abs) if partial else None
    if prior:
        recs = carry_forward(recs, prior)
        started_orig = prior.get("started") or started
    state, fblock = fundamentals_freshness(outdir_abs)
    stale = fblock if (state == "stale" and not allow_stale) else None
    if stale:
        mark_stale(recs, stale.get("banner") or "STALE FUNDAMENTALS")
    manifest = _manifest(ticker, request_type, started_orig, finished, {"value": rf_v, "source": rf_src}, recs)
    if stale:
        manifest["fundamentals_stale"] = stale
    elif state == "unknown" and not allow_stale:
        manifest["fundamentals_stale"] = {
            "stale": None,
            "banner": ("FUNDAMENTALS FRESHNESS UNKNOWN: " + str((fblock or {}).get("reason") or "no dates to judge by")
                       + ". Statement-driven jobs were NOT downgraded; confirm the latest reported period "
                       "against the issuer's release before relying on them")}
    manifest["quarantine"] = run_validator(outdir_abs, ticker)
    manifest["attention"] = attention(manifest)
    _write_text(outdir_abs / "pack_manifest.json", json.dumps(manifest, indent=2) + "\n")

    optional = {j.label for j in jobs if j.optional}
    bad_jobs = [r["job"] for r in recs if r["status"] in ("failed", "timeout") and r["job"] not in optional]
    if bad_jobs:
        return manifest, 1
    if strict:
        trips = strict_trips(manifest, optional, state, allow_stale)
        if trips:
            print("run_pack --strict: exit 2, " + "; ".join(trips), file=sys.stderr)
            return manifest, 2
    return manifest, 0


def run_validator(outdir, ticker):
    """Write <outdir>/quarantine.json (tools/pack_validate.py) and return its summary for the manifest.
    Never raises: a validator failure is recorded, the pack stands."""
    try:
        import pack_validate
        res = pack_validate.validate(str(outdir), ticker)
        pack_validate.write(str(outdir), res)
        return {"file": "quarantine.json", "counts": res["counts"],
                "errors": [i["check"] for i in res["items"] if i["severity"] == "error"][:10]}
    except Exception as e:
        return {"file": None, "error": f"pack_validate failed: {type(e).__name__}: {e}"}


def strict_trips(manifest, optional, fresh_state, allow_stale):
    """What --strict objects to: non-optional degraded/empty jobs, stale (without --allow-stale) or
    unknown fundamentals freshness. [] when nothing trips."""
    trips = []
    soft = [r["job"] for r in manifest["jobs"]
            if r["status"] in ("degraded", "empty") and r["job"] not in optional]
    if soft:
        trips.append("degraded/empty job(s): " + ", ".join(soft))
    if fresh_state == "stale" and not allow_stale:
        trips.append("fundamentals freshness stale")
    elif fresh_state == "unknown" and not allow_stale:
        trips.append("fundamentals freshness unknown")
    return trips


def _read_prior_manifest(outdir):
    try:
        m = json.loads((Path(outdir) / "pack_manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return m if isinstance(m, dict) and isinstance(m.get("jobs"), list) else None


def carry_forward(recs, prior):
    """Partial invocation (--resume/--only/--skip): a job skipped NOW keeps the record it earned in the
    prior run (status, error, output, duration) plus `carried_from: <prior finished>`, so a failure is not
    laundered into `skipped`. A prior record that was itself `skipped`/`planned` is not worth carrying."""
    by = {r.get("job"): r for r in prior.get("jobs", []) if isinstance(r, dict)}
    out = []
    for r in recs:
        p = by.get(r["job"])
        if r["status"] == "skipped" and p and p.get("status") not in (None, "skipped", "planned"):
            r = dict(p, carried_from=p.get("carried_from") or prior.get("finished") or prior.get("started"))
        out.append(r)
    return out


def attention(manifest):
    """Jobs needing a human look (failed/timeout/degraded/empty) plus a flag for unknown freshness."""
    bad = [j["job"] for j in manifest["jobs"] if j["status"] in ("failed", "timeout", "degraded", "empty")]
    fs = manifest.get("fundamentals_stale")
    if isinstance(fs, dict) and fs.get("stale") is None:
        bad.append("fundamentals_freshness_unknown")
    q = manifest.get("quarantine") or {}
    if (q.get("counts") or {}).get("error"):
        bad.append("quarantine_errors")
    return bad


# Labels (prefix-matched) of jobs whose output rests on the statements in data_pack.json. Reconciled
# with pack_recipes: valuation_* (epv/reverse/dcf/scenario/comps/normalize/rim), quality, forensic,
# credit, factors (quant_factors value/quality legs), dividend. test_run_pack checks every entry
# matches a real recipe label.
STALE_SENSITIVE = ("valuation", "quality", "forensic", "credit", "factors", "dividend")


def fundamentals_freshness(outdir):
    """-> (state, block): state in fresh | stale | unknown | absent. `block` is the `fundamentals`
    block of <outdir>/data_pack.json. absent = no data_pack/fundamentals block (non-equity packs)."""
    try:
        f = json.loads((Path(outdir) / "data_pack.json").read_text(encoding="utf-8")).get("fundamentals")
    except (OSError, ValueError, AttributeError):
        return "absent", None
    if not isinstance(f, dict) or not f:
        return "absent", None
    s = f.get("stale")
    return ("stale" if s else "unknown" if s is None else "fresh"), f


def stale_fundamentals(outdir):
    """The `fundamentals` block of <outdir>/data_pack.json when it says stale, else None."""
    state, f = fundamentals_freshness(outdir)
    return f if state == "stale" else None


def mark_stale(recs, banner):
    """Downgrade statement-driven jobs that 'succeeded' on out-of-date statements: ok -> degraded,
    with the banner as a warning. Nothing is deleted; the digest must carry the banner."""
    for r in recs:
        if r["status"] == "ok" and str(r["job"]).startswith(STALE_SENSITIVE):
            r["status"] = "degraded"
            r["warnings"] = list(r.get("warnings") or []) + [banner[:200]]


def _manifest(ticker, request_type, started, finished, rf, recs, dry=False):
    summary = {s: sum(1 for r in recs if r["status"] == s) for s in STATUSES}
    if dry:
        summary["planned"] = sum(1 for r in recs if r["status"] == "planned")
    return {"schema": SCHEMA, "ticker": ticker, "request_type": request_type, "started": started,
            "finished": finished, "rf": rf, "summary": summary, "jobs": recs}


def load_manifest(path):
    """Read a pack manifest; the legacy bare-list format (per-run _run_pack.py) is
    normalised to the v1 dict shape with schema 0."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data.setdefault("schema", SCHEMA)
        data.setdefault("jobs", [])
        return data
    jobs = []
    for rec in data:
        code = rec.get("exit_code")
        note = rec.get("note") or ""
        if "skipped" in note and code is None:
            status = "skipped"
        elif code == 0:
            status = "ok"
        elif code == -9 or "timeout" in str(rec.get("error", "")):
            status = "timeout"
        else:
            status = "failed"
        outp = rec.get("output_path")
        jobs.append({"job": rec.get("label"),
                     "argv": str(rec.get("command", "")).split(),
                     "status": status, "exit_code": code,
                     "duration_s": rec.get("elapsed_s", 0.0),
                     "output": Path(outp).name if outp else None,
                     "error": rec.get("error"), "warnings": [note] if note else []})
    summary = {s: sum(1 for j in jobs if j["status"] == s) for s in STATUSES}
    return {"schema": 0, "ticker": None, "request_type": None, "started": None, "finished": None,
            "rf": None, "summary": summary, "jobs": jobs}


# ----------------------------------------------------------------------------- CLI

def main():
    p = argparse.ArgumentParser(description="Build the shared data pack for a committee run.")
    p.add_argument("ticker")
    p.add_argument("outdir")
    p.add_argument("--type", dest="rtype", required=True,
                   choices=list(pack_recipes.REQUEST_TYPES) + sorted(pack_recipes.ALIASES))
    p.add_argument("--peers", default="")
    p.add_argument("--book", default=None)
    p.add_argument("--only", default="")
    p.add_argument("--skip", default="")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--allow-stale", action="store_true",
                   help="do not downgrade statement-driven jobs when data_pack.json says the fundamentals are stale")
    p.add_argument("--strict", action="store_true",
                   help="exit 2 when a non-optional job is degraded/empty or fundamentals freshness is "
                        "stale (without --allow-stale) or unknown; exit 1 (failed job) still wins")
    a = p.parse_args()
    manifest, code = run_pack(a.ticker, a.outdir, a.rtype, peers=a.peers, book=a.book, allow_stale=a.allow_stale,
                              only=parse_list(a.only), skip=parse_list(a.skip), resume=a.resume,
                              workers=a.workers, dry_run=a.dry_run, strict=a.strict)
    if a.dry_run:
        jprint(manifest)
        sys.exit(0)
    bad = attention(manifest)
    jprint({"ticker": manifest["ticker"], "request_type": manifest["request_type"],
            "outdir": _disp(a.outdir, ROOT), "manifest": "pack_manifest.json",
            "rf": manifest["rf"], "summary": manifest["summary"], "attention": bad,
            "exit_code": code})
    sys.exit(code)


if __name__ == "__main__":
    main_guard(main)
