"""Offline tests for tools/run_pack.py, tools/pack_recipes.py and common.risk_free.

No network: the execution path runs tiny fake tools from a temp dir, the real recipes are
only validated statically / via --dry-run, and risk_free is exercised with RF_OVERRIDE and a
monkeypatched common.fred.

Run: python tests/test_run_pack.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import common  # noqa: E402
import pack_recipes  # noqa: E402
import run_pack  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"{'ok' if cond else 'FAIL':4s}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


ALL_TYPES = list(pack_recipes.REQUEST_TYPES)


def test_recipes_wellformed():
    for rt in ALL_TYPES + sorted(pack_recipes.ALIASES):
        jobs = pack_recipes.recipe(rt)
        labels = [j.label for j in jobs]
        check(f"recipe {rt}: non-empty", len(jobs) > 0, f"n={len(jobs)}")
        check(f"recipe {rt}: labels unique", len(labels) == len(set(labels)))
        missing = [j.argv[0] for j in jobs if not (ROOT / j.argv[0]).is_file()]
        check(f"recipe {rt}: tool paths exist", not missing, str(missing))
        bad_merge = [j.label for j in jobs
                     if (j.merge_into and j.out) or (j.merge_into and j.writes_own_files)]
        check(f"recipe {rt}: merge members have no out", not bad_merge, str(bad_merge))
        keys = {}
        for j in jobs:
            if j.merge_into:
                keys.setdefault(j.merge_into, []).append(j.merge_key or j.label)
        check(f"recipe {rt}: merge keys unique per file",
              all(len(v) == len(set(v)) for v in keys.values()))
        outs = [j.out for j in jobs if j.out] + list(keys)
        check(f"recipe {rt}: output filenames unique", len(outs) == len(set(outs)))
        unknown = [n for j in jobs for n in j.needs
                   if n not in ("peers", "book") and not n.startswith("file:")]
        check(f"recipe {rt}: needs vocabulary", not unknown, str(unknown))
        absolute = [j.label for j in jobs if any(os.path.isabs(t) or ":" in t[:3] for t in j.argv)]
        check(f"recipe {rt}: argv has no absolute paths", not absolute)
    try:
        pack_recipes.recipe("nonsense")
        check("recipe unknown type raises", False)
    except ValueError:
        check("recipe unknown type raises", True)


def _cli(args):
    return subprocess.run([sys.executable, str(ROOT / "tools" / "run_pack.py")] + args,
                          cwd=str(ROOT), capture_output=True, text=True, timeout=60)


def test_dry_run():
    with tempfile.TemporaryDirectory() as td:
        for rt in ALL_TYPES:
            out = Path(td) / f"out_{rt}"
            r = _cli(["XYZ", str(out), "--type", rt, "--dry-run", "--peers", "A,B"])
            try:
                m = json.loads(r.stdout)
            except ValueError:
                m = {}
            planned = [j for j in m.get("jobs", []) if j["status"] == "planned"]
            check(f"dry-run {rt}: exit 0 + planned jobs", r.returncode == 0 and len(planned) > 0,
                  f"rc={r.returncode} planned={len(planned)}")
            check(f"dry-run {rt}: summary counts", m.get("summary", {}).get("planned") == len(planned))
            check(f"dry-run {rt}: writes nothing", not out.exists())
            text = json.dumps(m)
            check(f"dry-run {rt}: no absolute paths",
                  td not in text and not re.search(r"[A-Za-z]:[\\/]", text.replace("\\\\", "\\")),
                  )
        r = _cli(["XYZ", str(Path(td) / "o"), "--type", "single-equity", "--dry-run",
                  "--only", "nope"])
        check("dry-run unknown --only label -> JSON error, exit 1",
              r.returncode == 1 and "error" in r.stdout and "Traceback" not in r.stderr)
        r = _cli([])
        check("no args: no traceback", "Traceback" not in r.stderr and r.returncode != 0)


# ---- execution path with fake tools ----------------------------------------------------

FAKES = {
    "ok.py": 'import sys; print(\'{"a": 1}\'); sys.stderr.write("some noise\\n")',
    "quiet.py": 'print(\'{"q": true}\')',
    "bad.py": 'print(\'{"error": "boom"}\'); raise SystemExit(1)',
    "crash.py": 'import sys; sys.stderr.write("Traceback blah\\n"); raise SystemExit(3)',
    "degr.py": 'print(\'{"errors": ["x"], "v": 2}\')',
    "empty.py": 'pass',
    "slow.py": 'import time; time.sleep(8); print("{}")',
    "m1.py": 'print(\'{"m": 1}\')',
    "m2.py": 'print(\'{"m": 2}\')',
    "m3.py": 'print(\'{"error": "m3 broke"}\'); raise SystemExit(1)',
    "own.py": 'import sys, pathlib; pathlib.Path(sys.argv[1], "own.json").write_text("{}"); print(\'{"wrote": 1}\')',
}


def J(label, script, *extra, **kw):
    return pack_recipes.Job(label, (script,) + tuple(extra), kw.get("out"), kw.get("timeout", 30),
                            tuple(kw.get("needs", ())), kw.get("merge_into"), kw.get("merge_key"),
                            kw.get("writes_own_files", False), kw.get("optional", False))


def test_execution():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "repo"
        root.mkdir()
        for name, body in FAKES.items():
            (root / name).write_text(body, encoding="utf-8")
        outdir = root / "theses" / "run1"
        jobs = [
            J("good", "ok.py", out="good.json"),
            J("quiet", "quiet.py", out="quiet.json"),
            J("failing", "bad.py", out="failing.json"),
            J("crashing", "crash.py", out="crashing.json"),
            J("degraded", "degr.py", out="degraded.json"),
            J("emptyout", "empty.py", out="emptyout.json"),
            J("slow", "slow.py", out="slow.json", timeout=1),
            J("needs_peers", "ok.py", "{peers}", out="np.json", needs=["peers"]),
            J("needs_book", "ok.py", "--book", "{book}", out="nb.json", needs=["book"]),
            J("m1", "m1.py", merge_into="merged.json", merge_key="one"),
            J("m2", "m2.py", merge_into="merged.json", merge_key="two"),
            J("m3", "m3.py", merge_into="merged.json", merge_key="three", optional=True),
            J("own", "own.py", "{outdir}", out="own.json", writes_own_files=True),
            J("opt_fail", "bad.py", out="optfail.json", optional=True),
        ]
        rf = lambda tenor: (0.0123, "test")  # noqa: E731
        m, code = run_pack.run_pack("T", outdir, "single-equity", jobs=jobs, root=root,
                                    workers=4, rf_fn=rf)
        st = {j["job"]: j for j in m["jobs"]}
        check("exec: manifest schema/ticker/rf",
              m["schema"] == 1 and m["ticker"] == "T" and m["rf"] == {"value": 0.0123, "source": "test"})
        check("exec: order preserved", [j["job"] for j in m["jobs"]] == [j.label for j in jobs])
        check("exec: ok", st["good"]["status"] == "ok" and st["good"]["exit_code"] == 0
              and st["good"]["output"] == "good.json")
        check("exec: output written", json.loads((outdir / "good.json").read_text()) == {"a": 1})
        check("exec: stderr -> logs/<label>.err only when non-empty",
              (outdir / "logs" / "good.err").read_text().strip() == "some noise"
              and not (outdir / "logs" / "quiet.err").exists())
        check("exec: {error} json => failed", st["failing"]["status"] == "failed"
              and st["failing"]["error"] == "boom" and st["failing"]["exit_code"] == 1)
        check("exec: failed output not written", not (outdir / "failing.json").exists())
        check("exec: non-zero exit w/o json => failed w/ stderr tail",
              st["crashing"]["status"] == "failed" and "Traceback" in st["crashing"]["error"]
              and st["crashing"]["exit_code"] == 3)
        check("exec: errors[] => degraded + warnings",
              st["degraded"]["status"] == "degraded" and any("x" in w for w in st["degraded"]["warnings"])
              and (outdir / "degraded.json").exists())
        check("exec: empty stdout => degraded", st["emptyout"]["status"] == "degraded"
              and not (outdir / "emptyout.json").exists())
        check("exec: timeout", st["slow"]["status"] == "timeout" and st["slow"]["exit_code"] is None
              and st["slow"]["duration_s"] < 6, f"{st['slow']['duration_s']}s")
        check("exec: unmet needs => skipped w/ reason",
              st["needs_peers"]["status"] == "skipped" and "peers" in st["needs_peers"]["error"]
              and st["needs_book"]["status"] == "skipped" and "book" in st["needs_book"]["error"])
        merged = json.loads((outdir / "merged.json").read_text())
        check("exec: merged file keyed once", merged.get("one") == {"m": 1} and merged.get("two") == {"m": 2}
              and merged.get("three") == {"error": "m3 broke"}, str(merged))
        check("exec: merge member statuses/outputs",
              st["m1"]["output"] == "merged.json" and st["m3"]["status"] == "failed"
              and st["m3"]["output"] is None)
        check("exec: writes_own_files", st["own"]["status"] == "ok" and st["own"]["output"] == "own.json")
        check("exec: summary counts",
              m["summary"] == {"ok": 5, "degraded": 2, "empty": 0, "failed": 4, "timeout": 1, "skipped": 2},
              str(m["summary"]))
        check("exec: exit 1 on non-optional failure", code == 1)
        text = (outdir / "pack_manifest.json").read_text()
        check("exec: manifest file == returned manifest", json.loads(text) == m)
        check("exec: no absolute host paths in manifest",
              td not in text and str(root) not in text and not re.search(r"[A-Za-z]:[\\/]", text.replace("\\\\", "\\")))
        check("exec: relative paths", st["good"]["argv"] == ["ok.py"]
              and st["own"]["argv"] == ["own.py", "theses/run1"], str(st["own"]["argv"]))
        check("exec: outputs relative to outdir",
              all(j["output"] is None or not os.path.isabs(j["output"]) for j in m["jobs"]))

        # resume: only previously-failed/missing jobs rerun
        (outdir / "good.json").write_text('{"a": "marker"}\n')
        m2, _ = run_pack.run_pack("T", outdir, "single-equity", jobs=jobs, root=root, resume=True,
                                  workers=4, rf_fn=rf, only=["good", "quiet", "m1", "m2"])
        s2 = {j["job"]: j for j in m2["jobs"]}
        check("resume: existing output skipped, prior record carried",
              s2["good"]["status"] == "ok" and s2["good"].get("carried_from")
              and json.loads((outdir / "good.json").read_text()) == {"a": "marker"})
        check("resume: merged members carried, file preserved",
              s2["m1"]["status"] == "ok" and s2["m1"].get("carried_from")
              and json.loads((outdir / "merged.json").read_text()).get("three") == {"error": "m3 broke"})
        check("resume: --only skip carries the prior failure/timeout, not a fresh 'skipped'",
              s2["slow"]["status"] == "timeout" and s2["failing"]["status"] == "failed"
              and s2["slow"].get("carried_from") == m["finished"])
        check("resume: carried non-optional failure still gives exit 1", _ == 1)
        check("resume: original start kept, summary from merged records",
              m2["started"] == m["started"] and m2["summary"] == m["summary"], str(m2["summary"]))
        check("resume: attention lists the carried failures",
              {"failing", "crashing", "slow"} <= set(m2["attention"]))

        # --skip + exit code 0 when only optional jobs fail
        okjobs = [J("a", "ok.py", out="a.json"), J("o", "bad.py", out="o.json", optional=True),
                  J("b", "bad.py", out="b.json")]
        m3, code3 = run_pack.run_pack("T", root / "theses" / "run2", "fund", jobs=okjobs, root=root,
                                      skip=["b"], rf_fn=rf)
        s3 = {j["job"]: j for j in m3["jobs"]}
        check("--skip: skipped + exit 0 (optional failure tolerated)",
              s3["b"]["status"] == "skipped" and s3["o"]["status"] == "failed" and code3 == 0)

        # dry-run through the API writes nothing
        m4, _ = run_pack.run_pack("T", root / "theses" / "run3", "fund", jobs=okjobs, root=root,
                                  dry_run=True)
        check("dry-run API: planned + nothing written",
              {j["status"] for j in m4["jobs"]} == {"planned"} and not (root / "theses" / "run3").exists())


def test_carry_forward_and_freshness():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "repo"
        root.mkdir()
        for name, body in FAKES.items():
            (root / name).write_text(body, encoding="utf-8")
        rf = lambda tenor: (0.01, "test")  # noqa: E731
        outdir = root / "theses" / "r"
        jobs = [J("a", "ok.py", out="a.json"), J("b", "bad.py", out="b.json"), J("c", "quiet.py", out="c.json")]
        m1, c1 = run_pack.run_pack("T", outdir, "fund", jobs=jobs, root=root, rf_fn=rf)
        check("carry: full run with a failing job exits 1", c1 == 1 and m1["summary"]["failed"] == 1)
        (outdir / "c.json").unlink()
        m2, c2 = run_pack.run_pack("T", outdir, "fund", jobs=jobs, root=root, rf_fn=rf, resume=True)
        s2 = {j["job"]: j for j in m2["jobs"]}
        check("carry: --resume keeps the failure (b not re-run: output absent so it re-runs and fails again)",
              s2["b"]["status"] == "failed" and c2 == 1)
        check("carry: resume carries ok a and re-runs missing c",
              s2["a"]["status"] == "ok" and s2["a"].get("carried_from") == m1["finished"]
              and s2["c"]["status"] == "ok" and "carried_from" not in s2["c"])
        m3, c3 = run_pack.run_pack("T", outdir, "fund", jobs=jobs, root=root, rf_fn=rf, only=["a"])
        s3 = {j["job"]: j for j in m3["jobs"]}
        check("carry: --only a keeps b's failure (status, error, exit_code) and exit 1",
              s3["b"]["status"] == "failed" and s3["b"]["error"] == "boom" and s3["b"]["exit_code"] == 1
              and "carried_from" in s3["b"] and c3 == 1)
        check("carry: summary counts from merged records", m3["summary"]["failed"] == 1 and m3["summary"]["ok"] == 2
              and m3["summary"]["skipped"] == 0, str(m3["summary"]))
        check("carry: attention from merged records", m3["attention"] == ["b"])
        # a prior 'skipped' record is not carried over a fresh one
        o2 = root / "theses" / "r2"
        run_pack.run_pack("T", o2, "fund", jobs=jobs, root=root, rf_fn=rf, skip=["b"])
        m4, c4 = run_pack.run_pack("T", o2, "fund", jobs=jobs, root=root, rf_fn=rf, only=["a"])
        s4 = {j["job"]: j for j in m4["jobs"]}
        check("carry: prior skipped stays skipped (nothing to carry)", s4["b"]["status"] == "skipped"
              and "carried_from" not in s4["b"] and c4 == 0)
        # non-partial run does not carry
        m5, _ = run_pack.run_pack("T", outdir, "fund", jobs=jobs, root=root, rf_fn=rf)
        check("carry: full re-run carries nothing", all("carried_from" not in j for j in m5["jobs"]))

        # three-state freshness
        vj = [J("valuation_x", "ok.py", out="v.json"), J("technicals", "quiet.py", out="t.json")]
        for name, fund, want in (("unk", {"stale": None, "reason": "no fiscal year-end dates"}, "unknown"),
                                 ("stl", {"stale": True, "banner": "STALE FUNDAMENTALS: x"}, "stale"),
                                 ("fr", {"stale": False}, "fresh")):
            od = root / "theses" / name
            od.mkdir(parents=True)
            (od / "data_pack.json").write_text(json.dumps({"fundamentals": fund}))
            m, _ = run_pack.run_pack("T", od, "single-equity", jobs=vj, root=root, rf_fn=rf)
            check(f"freshness {want}: state", run_pack.fundamentals_freshness(od)[0] == want)
            st = {j["job"]: j["status"] for j in m["jobs"]}
            if want == "unknown":
                fs = m.get("fundamentals_stale")
                check("freshness unknown: manifest block + banner, jobs NOT downgraded",
                      fs and fs["stale"] is None and fs["banner"].startswith("FUNDAMENTALS FRESHNESS UNKNOWN")
                      and st["valuation_x"] == "ok", str(fs))
                check("freshness unknown: in the attention list", "fundamentals_freshness_unknown" in m["attention"])
            elif want == "stale":
                check("freshness stale: statement jobs downgraded", st["valuation_x"] == "degraded"
                      and st["technicals"] == "ok" and m["fundamentals_stale"]["stale"] is True)
            else:
                check("freshness fresh: no block, no downgrade", "fundamentals_stale" not in m
                      and st["valuation_x"] == "ok" and m["attention"] == [])
        no_pack = root / "theses" / "np"
        m, _ = run_pack.run_pack("T", no_pack, "single-equity", jobs=vj, root=root, rf_fn=rf)
        check("freshness absent (no data_pack): no block", "fundamentals_stale" not in m
              and run_pack.fundamentals_freshness(no_pack) == ("absent", None))


def test_strict():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "repo"
        root.mkdir()
        for name, body in FAKES.items():
            (root / name).write_text(body, encoding="utf-8")
        rf = lambda tenor: (0.01, "test")  # noqa: E731

        def go(name, jobs, fund=None, **kw):
            od = root / "theses" / name
            od.mkdir(parents=True)
            if fund is not None:
                (od / "data_pack.json").write_text(json.dumps({"fundamentals": fund}))
            return run_pack.run_pack("T", od, "single-equity", jobs=jobs, root=root, rf_fn=rf, **kw)
        good = [J("a", "ok.py", out="a.json")]
        deg = [J("a", "ok.py", out="a.json"), J("d", "degr.py", out="d.json")]
        m, c = go("s1", deg)
        check("strict off: degraded job leaves exit 0", c == 0 and "d" in m["attention"])
        m, c = go("s2", deg, strict=True)
        check("strict: degraded non-optional job -> exit 2", c == 2 and (root / "theses" / "s2" / "pack_manifest.json").exists())
        m, c = go("s3", [J("a", "ok.py", out="a.json"), J("e", "empty.py", out="e.json")], strict=True)
        check("strict: empty non-optional job -> exit 2", c == 2)
        m, c = go("s4", [J("a", "ok.py", out="a.json"), J("d", "degr.py", out="d.json", optional=True)], strict=True)
        check("strict: optional degraded job does not trip", c == 0)
        m, c = go("s5", good, fund={"stale": None, "reason": "x"}, strict=True)
        check("strict: unknown fundamentals freshness -> exit 2", c == 2)
        m, c = go("s6", good, fund={"stale": True, "banner": "STALE FUNDAMENTALS: x"}, strict=True)
        check("strict: stale fundamentals -> exit 2", c == 2)
        m, c = go("s7", good, fund={"stale": True, "banner": "STALE FUNDAMENTALS: x"}, strict=True, allow_stale=True)
        check("strict: stale + --allow-stale does not trip", c == 0)
        m, c = go("s8", good, fund={"stale": False}, strict=True)
        check("strict: fresh and all ok -> exit 0", c == 0)
        m, c = go("s9", deg + [J("f", "bad.py", out="f.json")], strict=True)
        check("strict: a failed job still exits 1", c == 1)


def test_stale_sensitive_labels():
    labels = [j.label for rt in ALL_TYPES for j in pack_recipes.recipe(rt)]
    missing = [p for p in run_pack.STALE_SENSITIVE if not any(lb.startswith(p) for lb in labels)]
    check("STALE_SENSITIVE: every entry matches a real recipe job label", not missing, str(missing))
    check("STALE_SENSITIVE: the statement-driven single-equity jobs are all covered",
          all(any(lb.startswith(p) for p in run_pack.STALE_SENSITIVE)
              for lb in ("valuation_dcf", "valuation_epv", "quality", "forensic", "credit", "factors", "dividend")))
    check("STALE_SENSITIVE: price-based jobs are not", not any(
        lb.startswith(run_pack.STALE_SENSITIVE) for lb in ("technicals", "regime", "options", "attribution", "crowding")))
    single = [j.label for j in pack_recipes.recipe("single-equity")]
    check("recipe: edgar_facts is a single-equity job", "edgar_facts" in single)


def test_load_manifest():
    base = ROOT / "theses"
    legacy = None
    raw = None
    if base.is_dir():
        for p in sorted(base.glob("*/pack_manifest.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, list) and data:
                legacy, raw = p, data
                break
    if legacy is None:
        print("skip  load_manifest legacy  (no bare-list pack manifest in this checkout)")
        return
    m = run_pack.load_manifest(legacy)
    check("load_manifest legacy: schema 0 + jobs", m["schema"] == 0 and len(m["jobs"]) == len(raw),
          str(len(m["jobs"])))
    j0 = m["jobs"][0]
    check("load_manifest legacy: v1 job shape",
          all(k in j0 for k in ("job", "argv", "status", "exit_code", "duration_s", "output", "error",
                                "warnings")) and isinstance(j0["argv"], list))
    ok = sum(1 for rec in raw if rec.get("exit_code") == 0)
    expected_output = Path(raw[0]["output_path"]).name if raw[0].get("output_path") else None
    check("load_manifest legacy: statuses + summary",
          m["summary"]["ok"] == ok and j0["output"] == expected_output, str(m["summary"]))
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "pack_manifest.json"
        v1 = {"schema": 1, "ticker": "X", "jobs": []}
        p.write_text(json.dumps(v1))
        check("load_manifest v1 passthrough", run_pack.load_manifest(p)["schema"] == 1)


def test_risk_free():
    saved_env = os.environ.get("RF_OVERRIDE")
    saved_fred = common.fred
    try:
        os.environ["RF_OVERRIDE"] = "0.031"
        check("risk_free: override", common.risk_free() == (0.031, "override")
              and common.risk_free("10y") == (0.031, "override"))

        os.environ.pop("RF_OVERRIDE", None)
        import pandas as pd
        seen = []

        def fake(series_id, start="2000-01-01"):
            seen.append(series_id)
            return pd.Series([3.0, 4.5])
        common.fred = fake
        v, src = common.risk_free("3m")
        check("risk_free: FRED 3m", abs(v - 0.045) < 1e-12 and src == "FRED:DGS3MO", f"{v} {src}")
        v, src = common.risk_free("10y")
        check("risk_free: FRED 10y", src == "FRED:DGS10" and seen == ["DGS3MO", "DGS10"])

        def boom(*a, **k):
            raise RuntimeError("no network")
        common.fred = boom
        check("risk_free: fred failure -> fallback, never raises",
              common.risk_free() == (0.04, "fallback:0.04"))
        common.fred = lambda *a, **k: pd.Series([], dtype=float)
        check("risk_free: empty series -> fallback", common.risk_free() == (0.04, "fallback:0.04"))
        common.fred = lambda *a, **k: pd.Series([float("nan")])
        check("risk_free: NaN -> fallback", common.risk_free() == (0.04, "fallback:0.04"))
        common.fred = fake
        check("risk_free: unknown tenor -> fallback", common.risk_free("30y") == (0.04, "fallback:0.04"))
        os.environ["RF_OVERRIDE"] = "abc"
        common.fred = boom
        check("risk_free: unparseable override + fred failure -> fallback",
              common.risk_free() == (0.04, "fallback:0.04"))
        os.environ["RF_OVERRIDE"] = ""
        common.fred = fake
        check("risk_free: empty override ignored", common.risk_free()[1] == "FRED:DGS3MO")
    finally:
        common.fred = saved_fred
        if saved_env is None:
            os.environ.pop("RF_OVERRIDE", None)
        else:
            os.environ["RF_OVERRIDE"] = saved_env


if __name__ == "__main__":
    test_recipes_wellformed()
    test_dry_run()
    test_execution()
    test_carry_forward_and_freshness()
    test_strict()
    test_stale_sensitive_labels()
    test_load_manifest()
    test_risk_free()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        sys.exit(1)
    print("all run_pack tests passed")
