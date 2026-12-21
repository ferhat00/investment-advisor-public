"""Create the canonical run folder for a committee run (see ORCHESTRATOR.md defaults).

Layout enforced:
  theses/<YYYY-MM-DD>-<ID>/
    reports/        one <agent>.md per seat + redteam-*.md — ALWAYS persisted
    logs/           <tool>.err stderr captures
    charts/         report_builder / chart-pack output
    sources/        primary-source extracts (filing_facts.json, release text) — TRACKED, unlike logs/
    (data packs *.json + prices.csv live at the run root; THESIS.md, run_log.md,
     SHARED_DIGEST.md are written at the root by the orchestrator)

Refuses `--profile deep --mode simulated` (a deep run is a real committee). roster.core is written empty;
an empty or missing list means tools/verdicts.py uses the legacy core six for quorum.

Also writes run_manifest.json (schema 2) at the run root, with `model` (--model, else the platform
preset's cio, else env COMMITTEE_MODEL, else null), `platform` / `preset` / `models_choice` (from
config/models.json via tools/models.py; --platform/--preset or env COMMITTEE_PLATFORM /
COMMITTEE_PRESET), and `prompt_sha` (tools/prompt_version.py, null if it cannot be computed) so the
run is attributable, and `source` (--source, one of decision_scoring.SOURCES: user-prompt | screen |
watch-trigger | holding-review; null when absent) so a decision logged with --from-run can pick up
its `- Source:` line; tools/verdicts.py keys off it (schema 2 runs are linted for the THESIS
template sections as well).

Writes the first models.json (tools/models.py log), which roster, run_cost and decision_log then keep
current. Refuses to start when origin/main has newer pipeline code than this checkout (code_state);
--allow-stale overrides, and the manifest records code_sha and code_behind.

Run-ID rule (one rule, no hand renaming): the ID is the Yahoo symbol verbatim (`ENR.DE`, `HLN.L`,
`1211.HK`) or a theme label (`NUCLEAR-SCAN`), restricted to [A-Za-z0-9._-] and never starting with
a dot. tools/prior_context.py matches folders on the issuer root, so `ENR.DE` and legacy `ENR`
folders resolve to the same name. The date is the UTC date (DEC ids are UTC too). If the folder
already holds a run, a new `<date>-<ID>-HHMM` folder is created instead of silently reusing it;
pass --reuse to re-enter the existing folder on purpose.

CLI: python run_scaffold.py NVDA [date] [--type T] [--profile P] [--mode committee|simulated]
                            [--symbol YAHOO] [--platform P] [--preset PRESET] [--model ID]
                            [--source user-prompt|screen|watch-trigger|holding-review] [--reuse]
                            [--allow-stale]
     ->  {"run_dir": "theses/2026-07-10-NVDA", ...}
"""
import argparse
import json
import os
import re
import subprocess

from common import jprint, main_guard
from decision_log import now_utc
from decision_scoring import SOURCES, norm_source
from prompt_version import prompt_sha
import models as models_cfg

SUBDIRS = ("reports", "logs", "charts", "sources")
_ID_OK = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}")


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# What a run executes. A stale copy silently runs last week's pipeline (19 Dec 2026: a run on a day-old
# branch had no models.json step at all). The excluded config files change with ordinary thesis runs.
CODE_PATHS = ("ORCHESTRATOR.md", "agents", "tools", "config", "scripts", ":(exclude)config/data_defects.json",
              ":(exclude)config/decision_check_exempt.json", ":(exclude)config/peers.json")
SKIP_CODE_CHECK = "COMMITTEE_SKIP_CODE_CHECK"   # tests only


def code_state(repo=ROOT, fetch=True):
    """{code_sha, code_behind, note?}: pipeline files that are newer on origin/main than in this checkout.
    code_behind is None (with a note) when that cannot be told: offline clone, shallow CI checkout."""
    def git(*args, timeout=10):
        try:
            return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout,
                                  env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        except (OSError, subprocess.TimeoutExpired):
            return None

    def names(*args):
        r = git("diff", "--name-only", *args, "--", *CODE_PATHS)
        return set(r.stdout.splitlines()) if r and r.returncode == 0 else None

    head = git("rev-parse", "--short=12", "HEAD")
    out = {"code_sha": head.stdout.strip() if head and head.returncode == 0 else None, "code_behind": None}
    if os.environ.get(SKIP_CODE_CHECK):
        return dict(out, note="code check skipped")
    got = git("fetch", "--quiet", "origin", "main", timeout=20) if fetch else None
    # changed on main since this branch left it, and still different here (a cherry-pick is not behind)
    newer, differs = names("HEAD...origin/main"), names("HEAD", "origin/main")
    if newer is None or differs is None:
        return dict(out, note="could not compare this checkout with origin/main")
    out["code_behind"] = sorted(newer & differs)
    if fetch and not (got and got.returncode == 0):
        out["note"] = "could not fetch origin/main; compared with the last fetched copy"
    return out


def clean_run_id(run_id):
    """Validated run ID, or ValueError. No silent rewriting: a bad ID is the caller's bug."""
    rid = str(run_id or "").strip()
    if not _ID_OK.fullmatch(rid) or ".." in rid:
        raise ValueError(f"run id {run_id!r}: use the Yahoo symbol or a label made of "
                         "[A-Za-z0-9._-], not starting with a dot")
    return rid


def scaffold(run_id, run_date=None, request_type=None, profile="standard", mode="committee",
             symbol=None, reuse=False, root=None, model=None, source=None,
             platform=None, preset=None, allow_stale=False):
    run_id = clean_run_id(run_id)
    if source is not None:
        source = norm_source(source)
        if source not in SOURCES:
            raise ValueError(f"--source must be one of {'/'.join(SOURCES)}; got {source!r}")
    if profile == "deep" and mode == "simulated":
        raise ValueError("--profile deep --mode simulated is refused: a deep run is a real committee. "
                         "Use --profile standard --mode simulated, or run where subagents can be spawned "
                         "(--profile deep --mode committee)")
    platform, platform_source = models_cfg.resolve_platform(platform)
    choice = models_cfg.choose(platform, preset, model)
    model = model or choice.get("cio")
    if choice["requires_model"] and not model:
        raise ValueError(f"--platform {platform} --preset {choice['preset']} needs --model <the model id of this "
                         "session>: every seat runs on it")
    # a run written outside this repo's theses/ (tests) says nothing about the checkout
    code = code_state() if root is None else {"code_sha": None, "code_behind": None, "note": "not checked"}
    if code["code_behind"] and not allow_stale:
        shown = ", ".join(code["code_behind"][:6]) + (" ..." if len(code["code_behind"]) > 6 else "")
        raise ValueError(f"this checkout runs old pipeline code: {len(code['code_behind'])} file(s) are newer on "
                         f"origin/main ({shown}). Update it (on main: `git pull --ff-only`; on a branch: start the run "
                         "in a new worktree from origin/main), re-read ORCHESTRATOR.md, then scaffold again. "
                         "--allow-stale overrides and is recorded")
    now = now_utc()
    run_date = run_date or now.date().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", run_date):
        raise ValueError(f"run date {run_date!r} is not YYYY-MM-DD")
    root = root or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "theses")
    run_dir = os.path.join(root, f"{run_date}-{run_id}")
    collided = None
    if not reuse and os.path.isdir(run_dir) and os.listdir(run_dir):
        collided = os.path.basename(run_dir)
        stamp, n = now.strftime("%H%M"), 0
        run_dir = os.path.join(root, f"{run_date}-{run_id}-{stamp}")
        while os.path.isdir(run_dir) and os.listdir(run_dir):   # same minute: step forward
            n += 1
            run_dir = os.path.join(root, f"{run_date}-{run_id}-{(int(stamp) + n) % 10000:04d}")
    created = []
    for sub in ("",) + SUBDIRS:
        p = os.path.join(run_dir, sub) if sub else run_dir
        if not os.path.isdir(p):
            os.makedirs(p)
            created.append(sub or ".")
    manifest_path = os.path.join(run_dir, "run_manifest.json")
    if not os.path.isfile(manifest_path):
        try:
            psha = prompt_sha()
        except ValueError:
            psha = None
        manifest = {"schema": 2, "run_id": run_id, "symbol": symbol or run_id, "date": run_date,
                    "created_utc": now.isoformat() + "Z", "folder": os.path.basename(run_dir),
                    "request_type": request_type, "profile": profile, "mode": mode,
                    "roster": {"voting": [], "overlays": [], "redteam": [], "core": []},
                    "seats": {}, "dec_id": None, "status": "open",
                    "platform": choice["platform"], "platform_source": platform_source,
                    "preset": choice["preset"],
                    "code_sha": code["code_sha"], "code_behind": code["code_behind"],
                    "models_choice": {
                        "label": choice["label"], "description": choice["description"],
                        "inherit": choice["inherit"], "launcher": choice["launcher"],
                        "map": choice["map"],
                        "baseline": choice["map"].get("haiku"),
                    },
                    "model": model, "prompt_sha": psha, "source": source}
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
            fh.write("\n")
        created.append("run_manifest.json")
        if models_cfg.refresh(run_dir):
            created.append("models.json")
    rel = os.path.relpath(run_dir, os.getcwd()).replace(os.sep, "/")
    out = {"run_dir": rel, "created": created, "layout": list(SUBDIRS),
           "platform": choice["platform"], "preset": choice["preset"], "model": model,
           "note": "data packs at run root; agent reports -> reports/; stderr -> logs/<tool>.err; "
                   "charts -> charts/; primary-source extracts -> sources/ (tracked)"}
    warnings = [code["note"]] if code.get("note") and root is None else []
    if platform_source == "default":
        warnings.append(f"no --platform given and the host was not recognised: recorded as {platform}. "
                        "If that is wrong, fix it now with models.py apply <run> --platform ... --write")
    if warnings:
        out["warnings"] = warnings
    if collided:
        out["collision"] = f"{collided} already holds a run; created a -HHMM folder (use --reuse to re-enter)"
    return out


def main():
    ap = argparse.ArgumentParser(description="Create the canonical committee run folder.")
    ap.add_argument("run_id")
    ap.add_argument("run_date", nargs="?", default=None, help="YYYY-MM-DD (default: today, UTC)")
    ap.add_argument("--type", dest="request_type", default=None)
    ap.add_argument("--profile", default="standard")
    ap.add_argument("--mode", choices=("committee", "simulated"), default="committee")
    ap.add_argument("--symbol", default=None, help="Yahoo symbol when the run id is a label")
    ap.add_argument("--platform", default=None,
                    help="host platform from config/models.json (default: env COMMITTEE_PLATFORM or claude)")
    ap.add_argument("--preset", default=None,
                    help="model preset for that platform (default: env COMMITTEE_PRESET or platform default)")
    ap.add_argument("--model", default=None,
                    help="CIO model id (default: preset cio, else env COMMITTEE_MODEL)")
    ap.add_argument("--source", default=None, help="where the idea came from: " + " | ".join(SOURCES)
                    + " (recorded in the manifest; decision_log new --from-run copies it)")
    ap.add_argument("--allow-stale", action="store_true",
                    help="run although origin/main has newer pipeline code (recorded in the manifest)")
    ap.add_argument("--reuse", action="store_true", help="re-enter an existing run folder")
    a = ap.parse_args()
    jprint(scaffold(a.run_id, a.run_date, a.request_type, a.profile, a.mode, a.symbol, a.reuse,
                    model=a.model, source=a.source, platform=a.platform, preset=a.preset,
                    allow_stale=a.allow_stale))


if __name__ == "__main__":
    main_guard(main)
