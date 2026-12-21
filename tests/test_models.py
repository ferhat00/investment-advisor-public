#!/usr/bin/env python3
"""Platform model presets (tools/models.py + config/models.json). Offline."""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import models  # noqa: E402
import run_scaffold as rs  # noqa: E402
import roster  # noqa: E402
import run_trace  # noqa: E402
import verdicts  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def test_config_and_resolve():
    cfg = models.config()
    check("models.json has default_platform", cfg.get("default_platform") == "claude")
    for pid in ("claude", "grok", "grokbot", "muse", "kilo"):
        check(f"platform {pid} listed", pid in models.platforms())
    check("claude tiered opus stays opus",
          models.resolve_tier("opus", "claude", "tiered") == "opus")
    check("kilo tiered maps opus to openrouter opus",
          "opus" in models.resolve_tier("opus", "kilo", "tiered-openrouter"))
    check("grok inherit uses cio for every tier",
          models.resolve_tier("haiku", "grok", "all-grok")
          == models.resolve_tier("opus", "grok", "all-grok")
          == "grok-4.7")
    ch = models.choose("muse", "spark")
    check("muse choose has cio and map", ch["cio"] == "muse-spark" and ch["map"]["sonnet"] == "muse-spark")
    cheap = models.choose("kilo", "cheap-openrouter")
    check("cheap-openrouter is inherit", cheap["inherit"] is True
          and cheap["map"]["opus"] == cheap["cio"])


def test_detect_and_list():
    listing = models.list_platforms()
    check("list returns five platforms", len(listing["platforms"]) == 5)
    kilo = models.list_platforms("kilo")
    check("list --platform kilo has presets", "tiered-openrouter" in kilo["presets"])
    env = dict(os.environ)
    try:
        os.environ.pop("COMMITTEE_PLATFORM", None)
        os.environ["GROK_SEAT_MODEL"] = "grok-4.7"
        d = models.detect()
        check("detect sees GROK_SEAT_MODEL hint",
              any(h.get("hint") == "GROK_SEAT_MODEL" for h in d["hits"]))
    finally:
        os.environ.clear()
        os.environ.update(env)


def test_scaffold_and_apply():
    env = dict(os.environ)
    try:
        for k in ("COMMITTEE_PLATFORM", "COMMITTEE_PRESET", "COMMITTEE_MODEL"):
            os.environ.pop(k, None)
        tmp = tempfile.mkdtemp(prefix="models_")
        rs.scaffold("MODTEST", "2099-06-01", root=tmp, platform="kilo",
                    preset="tiered-openrouter")
        man_path = os.path.join(tmp, "2099-06-01-MODTEST", "run_manifest.json")
        man = json.load(open(man_path, encoding="utf-8"))
        check("scaffold records platform+preset",
              man.get("platform") == "kilo" and man.get("preset") == "tiered-openrouter")
        check("scaffold cio from preset",
              "openrouter" in (man.get("model") or "") and "sonnet" in (man.get("model") or ""))
        check("scaffold models_choice map has three tiers",
              set((man.get("models_choice") or {}).get("map") or {}) >= {"haiku", "sonnet", "opus"})

        # Minimal roster plan write: hand-seed voting seats then apply runtime models.
        man["roster"]["models"] = {"fundamental": "sonnet", "forensic-bear": "opus",
                                   "tail-risk": "opus"}
        with open(man_path, "w", encoding="utf-8") as fh:
            json.dump(man, fh, indent=2)
        run_dir = os.path.join(tmp, "2099-06-01-MODTEST")
        applied = models.apply_run(run_dir, write=True)
        man2 = json.load(open(man_path, encoding="utf-8"))
        rt = (man2.get("roster") or {}).get("runtime_models") or {}
        check("apply writes runtime_models",
              "openrouter" in rt.get("fundamental", "") and "opus" in rt.get("forensic-bear", ""),
              str(rt))
        check("apply block echoes platform", applied.get("platform") == "kilo")

        # Grok inherit: every seat gets the same concrete id.
        out2 = rs.scaffold("GROKTEST", "2099-06-02", root=tmp, platform="grok",
                           preset="all-grok")
        gp = os.path.join(tmp, os.path.basename(out2["run_dir"]), "run_manifest.json")
        gm = json.load(open(gp, encoding="utf-8"))
        gm["roster"]["models"] = {"fundamental": "sonnet", "quant-researcher": "opus"}
        with open(gp, "w", encoding="utf-8") as fh:
            json.dump(gm, fh, indent=2)
        models.apply_run(os.path.dirname(gp), write=True)
        # dirname of gp is the run dir — wait, gp is .../run_manifest.json so dirname is run dir. Good.
        gm2 = json.load(open(gp, encoding="utf-8"))
        rt2 = (gm2.get("roster") or {}).get("runtime_models") or {}
        check("grok inherit collapses seats to one model",
              rt2.get("fundamental") == rt2.get("quant-researcher") == "grok-4.7", str(rt2))
    finally:
        os.environ.clear()
        os.environ.update(env)


def test_roster_runtime_on_write():
    tmp = tempfile.mkdtemp(prefix="roster_rt_")
    rd = os.path.join(tmp, "2099-06-03-RT")
    os.makedirs(os.path.join(rd, "reports"))
    man = {"run_id": "RT", "request_type": "single-equity", "profile": "standard",
           "platform": "claude", "preset": "tiered", "model": "claude-sonnet-5-5",
           "roster": {"voting": [], "overlays": [], "redteam": [], "core": []}}
    with open(os.path.join(rd, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(man, fh)
    with open(os.path.join(rd, "SHARED_DIGEST.md"), "w", encoding="utf-8") as fh:
        fh.write("# Digest\n\n**Question:** Evaluate RT over 12 months against VWRP.L.\n")
    for fn, d in (("credit.json", {"net_debt_ebitda": 0.5, "interest_coverage_ebit": 20, "altman_z": 4.0}),
                  ("dividend.json", {"dividend": {"yield_pct": 0.5}}),
                  ("data_pack.json", {"quote": {"pb": 3.0, "op_margin_pct": 15, "short_pct_float": 2,
                                               "quote_type": "EQUITY"}}),
                  ("crowding.json", {"short": {"days_to_cover": 2}}),
                  ("sentiment.json", {"market": {"composite_sentiment_percentile": 50}})):
        with open(os.path.join(rd, fn), "w", encoding="utf-8") as fh:
            json.dump(d, fh)
    p = roster.plan(rd, {"governance_event": False, "esg_flag": False, "listed_years": 20,
                         "refinancing_24m": False})
    roster.write(rd, p)
    man2 = json.load(open(os.path.join(rd, "run_manifest.json"), encoding="utf-8"))
    tiers = (man2.get("roster") or {}).get("models") or {}
    runtime = (man2.get("roster") or {}).get("runtime_models") or {}
    check("roster.write keeps abstract tiers",
          tiers.get("forensic-bear") == "opus" and tiers.get("fundamental") == "sonnet", str(tiers))
    check("roster.write fills runtime_models for claude tiered",
          runtime.get("forensic-bear") == "opus" and runtime.get("fundamental") == "sonnet",
          str(runtime))


def test_run_models_log():
    rd = os.path.join(tempfile.mkdtemp(prefix="models_log_"), "2099-06-04-ML")
    os.makedirs(rd)
    man = {"platform": "claude", "preset": "tiered", "model": "claude-opus-5-5",
           "models_choice": {"baseline": "haiku"},
           "roster": {"voting": ["fundamental"], "overlays": ["cro"], "redteam": ["redteam-tail"],
                      "core": ["fundamental"],
                      "models": {"fundamental": "sonnet", "cro": "sonnet", "redteam-tail": "opus"},
                      "runtime_models": {"fundamental": "sonnet", "cro": "sonnet",
                                         "redteam-tail": "opus"}}}
    with open(os.path.join(rd, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(man, fh)
    m0 = models.log_run(rd, write=True)
    check("models.json written", os.path.isfile(os.path.join(rd, "models.json")))
    f0 = m0["round1"]["voting"]["fundamental"]
    check("planned from runtime_models, used null without trace",
          f0 == {"tier": "sonnet", "planned": "sonnet", "used": None, "used_source": "not-observed"}, str(f0))
    with open(os.path.join(rd, "trace.jsonl"), "w", encoding="utf-8") as fh:
        for seat, model in (("fundamental", "claude-sonnet-5-5"), ("redteam-tail", "claude-opus-5-5"),
                            ("baseline", "claude-haiku-5-5")):
            fh.write(json.dumps({"seat": seat, "model": model}) + "\n")
    m1 = models.run_models(rd)
    check("used read from trace",
          m1["round1"]["voting"]["fundamental"]["used"] == "claude-sonnet-5-5"
          and m1["round2"]["redteam"]["redteam-tail"]["used"] == "claude-opus-5-5"
          and m1["baseline"]["used"] == "claude-haiku-5-5", str(m1))
    check("used_source names the trace", m1["round2"]["redteam"]["redteam-tail"]["used_source"] == "claude-trace")
    check("hierarchy keys", m1["cio"] == "claude-opus-5-5" and "cro" in m1["round1"]["overlays"])


def raises(fn, *needles):
    try:
        fn()
    except ValueError as e:
        return all(n in str(e) for n in needles)
    return False


def clean_env():
    hints = {h for p in models.platforms().values() for h in p.get("detect_hints") or []}
    for k in {"COMMITTEE_PLATFORM", "COMMITTEE_PRESET", "COMMITTEE_MODEL"} | hints:
        os.environ.pop(k, None)


def test_every_platform_logs_and_lints():
    """scaffold -> roster -> red team on each host: models.json exists throughout and passes the lint."""
    env, real_db = dict(os.environ), run_trace.KILO_DB
    tmp = tempfile.mkdtemp(prefix="models_all_")
    run_trace.KILO_DB = os.path.join(tmp, "absent.db")
    try:
        clean_env()
        ids = {"claude": "claude-opus-5-5", "grok": "grok-4.7", "grokbot": "grok-4.7", "muse": "muse-spark",
               "kilo": "deepseek/deepseek-v4.1-flash-1214"}
        for pid, mid in ids.items():
            out = rs.scaffold(f"ALL-{pid}", "2099-06-05", root=tmp, platform=pid, model=mid,
                              request_type="single-equity")
            rd = os.path.join(tmp, f"2099-06-05-ALL-{pid}")
            log = os.path.join(rd, "models.json")
            check(f"{pid}: scaffold writes models.json", "models.json" in out["created"] and os.path.isfile(log))
            check(f"{pid}: fresh log passes", models.check_log(rd)[0] == [], str(models.check_log(rd)))
            man = json.load(open(os.path.join(rd, "run_manifest.json"), encoding="utf-8"))
            man["roster"].update(voting=["fundamental", "forensic-bear"], overlays=["cro"],
                                 models={"fundamental": "sonnet", "forensic-bear": "opus", "cro": "sonnet"})
            json.dump(man, open(os.path.join(rd, "run_manifest.json"), "w", encoding="utf-8"))
            check(f"{pid}: a log behind the roster fails", "differ from the roster" in str(models.check_log(rd)[0]))
            roster.set_redteam(rd, "AVOID")
            errs, warns = models.check_log(rd)
            got = json.load(open(log, encoding="utf-8"))
            check(f"{pid}: set_redteam refreshes the log, every seat planned", errs == []
                  and got["round2"]["redteam"] and got["cio"] == mid and got["platform"] == pid, str(errs))
            check(f"{pid}: unobserved models are a warning", "not observed" in str(warns), str(warns))
            lint = [e for e in verdicts.lint_run(rd).get("error_details") or [] if e["kind"] == "models_log"]
            check(f"{pid}: run lint accepts the log", lint == [], str(lint))
            os.remove(log)
            check(f"{pid}: run lint fails without models.json",
                  "models_log" in [e["kind"] for e in verdicts.lint_run(rd).get("error_details") or []])
        check("kilo plans the session model on every seat",
              {e["planned"] for e in got["round1"]["voting"].values()} | {got["baseline"]["planned"]}
              == {ids["kilo"]}, str(got))
        # a hand-written file in another shape, and one with nulls
        json.dump({"host": "Muse", "rounds": []}, open(log, "w"))
        check("hand-written models.json fails", "not in the tool's format" in str(models.check_log(rd)[0]))
        got["cio"], got["round1"]["overlays"]["cro"]["planned"] = None, None
        json.dump(got, open(log, "w"))
        errs = str(models.check_log(rd)[0])
        check("null cio and null planned fail", "cio is null" in errs and "no planned model for: cro" in errs, errs)
        got["cio"] = ids["kilo"]
        got["round1"]["overlays"]["cro"].update(planned="opus", used="deepseek/x")
        got["round1"]["voting"]["fundamental"].update(planned="openrouter/deepseek/x", used="deepseek/x")
        json.dump(got, open(log, "w"))
        errs, warns = models.check_log(rd)
        check("a seat that ran on another model is warned about; a provider prefix is not a difference",
              errs == [] and "cro (planned opus" in str(warns) and "fundamental (planned" not in str(warns), str(warns))
    finally:
        run_trace.KILO_DB = real_db
        os.environ.clear()
        os.environ.update(env)


def test_platform_guards():
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="models_guard_")
    try:
        clean_env()
        check("non-Claude model without --platform is refused, naming the flag",
              raises(lambda: rs.scaffold("G1", "2099-06-06", root=tmp, model="deepseek/deepseek-v4.1-flash-1214"),
                     "--platform kilo"))
        check("openrouter Claude id on platform claude is refused",
              raises(lambda: models.choose("claude", None, "openrouter/anthropic/claude-opus-4.5"), "--platform"))
        check("kilo without a model is refused",
              raises(lambda: rs.scaffold("G2", "2099-06-06", root=tmp, platform="kilo"), "--model"))
        check("refusals create nothing", os.listdir(tmp) == [])
        out = rs.scaffold("G3", "2099-06-06", root=tmp)
        check("assumed platform is warned about", "not recognised" in str(out.get("warnings")), str(out))
        check("assumed platform is a lint warning",
              "assumed" in str(models.check_log(os.path.join(tmp, "2099-06-06-G3"))[1]))
        os.environ["GROK_SEAT_MODEL"] = "grok-4.7"
        check("host detected from its hint", models.resolve_platform() == ("grok", "detected"))
        rd = os.path.join(tmp, "2099-06-06-G3")
        man = json.load(open(os.path.join(rd, "run_manifest.json")))
        man.update(platform=None)
        json.dump(man, open(os.path.join(rd, "run_manifest.json"), "w"))
        check("log refuses to write a file of nulls", raises(lambda: models.log_run(rd, write=True), "no platform"))
    finally:
        os.environ.clear()
        os.environ.update(env)


def test_code_state():
    """A checkout behind origin/main on pipeline files is stale; on run output alone it is not."""
    tmp = tempfile.mkdtemp(prefix="stale_")
    up, work = os.path.join(tmp, "up"), os.path.join(tmp, "work")

    def git(d, *a):
        subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *a], check=True, capture_output=True)

    def commit(path, text):
        p = os.path.join(up, path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(text)
        git(up, "add", "-A")
        git(up, "commit", "-qm", path)

    skip = os.environ.pop(rs.SKIP_CODE_CHECK, None)
    try:
        os.makedirs(up)
        git(up, "init", "-q", "-b", "main")
        commit("tools/a.py", "1\n")
        subprocess.run(["git", "clone", "-q", up, work], check=True, capture_output=True)
        check("current checkout is not behind", rs.code_state(work)["code_behind"] == [])
        commit("theses/x/THESIS.md", "t\n")
        commit("config/data_defects.json", "{}\n")
        check("new runs on main do not make a checkout stale", rs.code_state(work)["code_behind"] == [])
        commit("tools/a.py", "2\n")
        st = rs.code_state(work)
        check("newer pipeline code on main is fetched and reported", st["code_behind"] == ["tools/a.py"]
              and st["code_sha"], str(st))
        os.rename(up, up + "-gone")
        st = rs.code_state(work)
        check("offline: falls back to the last fetched main, with a note", st["code_behind"] == ["tools/a.py"]
              and "could not fetch" in st["note"], str(st))
        st = rs.code_state(tmp)
        check("no git repo: a note, not an error", st["code_behind"] is None and st["note"], str(st))
        real = rs.code_state
        rs.code_state = lambda: {"code_sha": "x", "code_behind": ["tools/a.py"]}
        try:
            made = os.path.join(ROOT, "theses", "2099-06-07-STALE")
            check("scaffold refuses a stale checkout", raises(
                lambda: rs.scaffold("STALE", "2099-06-07", platform="claude"), "tools/a.py", "ORCHESTRATOR.md")
                and not os.path.isdir(made))
            rs.scaffold("STALE", "2099-06-07", platform="claude", allow_stale=True)
            man = json.load(open(os.path.join(made, "run_manifest.json")))
            check("--allow-stale is recorded", man["code_behind"] == ["tools/a.py"] and man["code_sha"] == "x")
        finally:
            rs.code_state = real
            shutil.rmtree(made, ignore_errors=True)
    finally:
        if skip is not None:
            os.environ[rs.SKIP_CODE_CHECK] = skip
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_every_platform_logs_and_lints()
    test_platform_guards()
    test_code_state()
    test_run_models_log()
    test_config_and_resolve()
    test_detect_and_list()
    test_scaffold_and_apply()
    test_roster_runtime_on_write()
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s)")
        sys.exit(1)
    print("\nall ok")


if __name__ == "__main__":
    main()
