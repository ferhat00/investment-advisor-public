"""Offline tests for tools/vocab.py, tools/verdicts.py and the run_manifest scaffold.

Run: python tests/test_verdicts.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TOOLS = os.path.join(ROOT, "tools")
sys.path.insert(0, TOOLS)

import vocab  # noqa: E402
import verdicts  # noqa: E402
import prior_context  # noqa: E402

# scaffolds below run in this checkout: they must not depend on the network or on how new the branch is
os.environ["COMMITTEE_SKIP_CODE_CHECK"] = "1"

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def base(seat="fundamental", **kw):
    v = {"schema": 1, "seat": seat, "round": 1, "stance": "LONG", "conviction": 6,
         "horizon_months": [12, 24], "currency": "EUR", "fair_value": 154, "entry_max": 125,
         "invalidation": {"price": None, "condition": "guide cut"}, "sizing_pct_nav": 3,
         "evidence": ["a"], "risks": ["b"], "changes_my_mind": "x", "summary": "one liner",
         "overlay": None, "expression": None}
    v.update(kw)
    return v


def report_text(obj):
    return "# Report\n\nbody\n\n## VERDICT — x\n\n```json\n" + json.dumps(obj) + "\n```\n"


def make_run(tmp, reports, mode="committee", voting=None, overlays=(), redteam=(), roster=True):
    os.makedirs(os.path.join(tmp, "reports"), exist_ok=True)
    voting = list(voting if voting is not None else [s for s in reports if s not in
                  vocab.NON_VOTING and not s.startswith("redteam-")])
    man = {"schema": 1, "run_id": "T", "date": "2099-01-01", "request_type": None,
           "profile": "standard", "mode": mode,
           "roster": {"voting": voting, "overlays": list(overlays), "redteam": list(redteam)}
           if roster else {"voting": [], "overlays": [], "redteam": []},
           "seats": {}, "dec_id": None, "status": "open"}
    with open(os.path.join(tmp, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(man, fh)
    for stem, obj in reports.items():
        with open(os.path.join(tmp, "reports", stem + ".md"), "w", encoding="utf-8") as fh:
            fh.write(obj if isinstance(obj, str) else report_text(obj))


def test_vocab():
    t = vocab.seat_to_tokens
    check("vocab LONG held", t("LONG", True) == ("ADD", "HOLD"))
    check("vocab LONG flat", t("LONG", False) == ("BUY",))
    check("vocab NEUTRAL", t("NEUTRAL", True) == ("HOLD",) and t("NEUTRAL", False) == ("PASS", "WATCH", "WAIT-FOR"))
    check("vocab AVOID", t("AVOID", True) == ("TRIM", "EXIT") and t("AVOID", False) == ("AVOID", "PASS"))
    check("vocab SHORT", t("SHORT", True) == ("EXIT", "SELL") and t("SHORT", False) == ("AVOID",))
    check("vocab NO_EDGE", t("NO_EDGE", True) == () and t("NO_EDGE", False) == ())
    check("vocab constants", vocab.SEAT_STANCES == ("LONG", "SHORT", "NEUTRAL", "AVOID", "NO_EDGE")
          and "cro" in vocab.NON_VOTING and len(vocab.CORE_SIX) == 6)
    check("vocab legacy aliases kept", {"ACCUMULATE"} <= vocab.LONGISH and "REDUCE" in vocab.SHORTISH
          and "NO-EDGE" in vocab.INFO)
    import decision_log
    check("decision_log STANCE_TOKENS unchanged", decision_log.STANCE_TOKENS == (
        "BUY", "ADD", "HOLD", "TRIM", "EXIT", "SELL", "PASS", "AVOID",
        "DE-RISK", "WAIT-FOR", "WATCH", "POLICY"))
    import decision_scoring
    check("decision_scoring sets unchanged",
          decision_scoring._LONGISH == {"HOLD", "BUY", "LONG", "ADD", "ACCUMULATE"}
          and decision_scoring._SHORTISH == {"PASS", "AVOID", "TRIM", "DE-RISK", "EXIT", "SELL", "SHORT", "REDUCE"}
          and decision_scoring._INFO == {"WAIT-FOR", "WATCH", "NEUTRAL", "NO-EDGE"})
    r = subprocess.run([sys.executable, "decision_log.py", "check"], cwd=TOOLS, capture_output=True, text=True)
    check("decision_log check exit 0", r.returncode == 0, r.stdout[:80].replace("\n", " "))


def test_extract_validate():
    obj, err = verdicts.extract_verdict(report_text(base()))
    check("extract happy", obj is not None and err is None and obj["seat"] == "fundamental")
    check("validate happy", verdicts.validate_verdict(obj, "fundamental") == [])
    txt = "## VERDICT\n```json\n{\"a\": 1}\n```\ntext\n```json\n" + json.dumps(base()) + "\n```\n"
    check("extract takes last block", verdicts.extract_verdict(txt)[0]["schema"] == 1)
    check("extract no heading", verdicts.extract_verdict("```json\n{}\n```")[1] is not None)
    check("extract no block", verdicts.extract_verdict("## VERDICT\nprose only")[1] is not None)
    check("extract bad json", "parse" in verdicts.extract_verdict("## VERDICT\n```json\n{bad\n```")[1])

    def errs(**kw):
        return verdicts.validate_verdict(base(**kw), "fundamental")
    check("err missing required", any("missing" in e for e in verdicts.validate_verdict({"schema": 1}, "x")))
    check("err bad stance", any("stance" in e for e in errs(stance="BUY")))
    check("err conviction range", any("conviction" in e for e in errs(conviction=11)))
    check("err conviction bool", any("conviction" in e for e in errs(conviction=True)))
    check("err round", any("round" in e for e in errs(round=3)))
    check("err horizon", any("horizon" in e for e in errs(horizon_months=[12])))
    check("err fair_value type", any("fair_value" in e for e in errs(fair_value="154")))
    check("err evidence >5", any("evidence" in e for e in errs(evidence=list("abcdef"))))
    check("err risks type", any("risks" in e for e in errs(risks=[1])))
    check("err overlay kind", any("overlay.kind" in e for e in errs(overlay={"kind": "x", "adjustment": "CLEAR"})))
    check("err overlay adj", any("overlay.adjustment" in e for e in errs(overlay={"kind": "cro", "adjustment": "SUPPORTS"})))
    check("overlay ok", errs(overlay={"kind": "cro", "adjustment": "CONSTRAIN"}) == [])
    check("err expression", any("expression" in e for e in errs(expression="SHORT")))
    check("redteam seat/round", len(verdicts.validate_verdict(base("redteam-bull", round=1), "redteam-bear")) == 2)
    check("redteam ok", verdicts.validate_verdict(base("redteam-bull", round=2), "redteam-bull") == [])


def test_legacy():
    tmp = tempfile.mkdtemp()
    try:
        check("legacy no manifest lint", verdicts.lint_run(tmp)["status"] == "legacy-skipped")
        check("legacy no manifest tally", verdicts.tally_run(tmp)["status"] == "legacy-skipped")
        with open(os.path.join(tmp, "run_manifest.json"), "w") as fh:
            json.dump({"run_id": "x"}, fh)
        check("legacy manifest w/o schema", verdicts.lint_run(tmp)["status"] == "legacy-skipped")
        r = subprocess.run([sys.executable, "verdicts.py", "lint", tmp, "--strict"], cwd=TOOLS,
                           capture_output=True, text=True)
        check("legacy strict exit 0", r.returncode == 0, r.stdout[:60].replace("\n", " "))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def test_committee():
    tmp = tempfile.mkdtemp()
    try:
        reports = {}
        for i, st in enumerate(["LONG", "LONG", "LONG", "AVOID", "SHORT"]):
            s = f"seat{i}"
            reports[s] = base(s, stance=st, conviction=4 + i)
        reports["noedge"] = base("noedge", stance="NO_EDGE", conviction=2)
        reports["cro"] = base("cro", stance="AVOID", conviction=9,
                              overlay={"kind": "cro", "adjustment": "HALT-ADDS"})
        reports["redteam-bear"] = base("redteam-bear", round=2, stance="AVOID")
        make_run(tmp, reports, redteam=["redteam-bear"], overlays=["cro"])
        lint = verdicts.lint_run(tmp)
        check("committee lint ok", lint["status"] == "ok" and lint["quorum"] is True, str(lint["status"]))
        t = verdicts.tally_run(tmp)
        check("tally counts", t["tally"] == {"LONG": 3, "AVOID": 1, "SHORT": 1}, str(t["tally"]))
        check("tally directional", t["directional"] == {"long": 3, "against": 2})
        check("split_flag 60/40", t["split_flag"] is True)
        check("no_edge listed", t["no_edge"] == ["noedge"])
        check("overlay excluded from tally", "cro" not in json.dumps(t["tally"]) and sum(t["tally"].values()) == 5)
        check("markdown table", t["markdown"].startswith("| agent | stance | conviction | one-liner |")
              and "redteam-bear" in t["markdown"] and "HALT-ADDS" in t["markdown"])
        check("mean_conviction", t["mean_conviction"]["LONG"] == 5.0, str(t["mean_conviction"]))
        cro_row = next(r for r in t["rows"] if r["seat"] == "cro")
        check("row carries sizing_pct_nav and overlay", cro_row["sizing_pct_nav"] == 3
              and cro_row["overlay"] == "HALT-ADDS", str(cro_row))
        r = subprocess.run([sys.executable, "verdicts.py", "tally", tmp, "--write"], cwd=TOOLS,
                           capture_output=True, text=True)
        check("tally --write", r.returncode == 0 and os.path.isfile(os.path.join(tmp, "verdicts.json")))

        # no split when lopsided
        r2 = {f"s{i}": base(f"s{i}", stance="LONG") for i in range(5)}
        r2["s5"] = base("s5", stance="AVOID")
        d2 = tempfile.mkdtemp()
        make_run(d2, r2)
        check("no split_flag 5/1", verdicts.tally_run(d2)["split_flag"] is False)
        shutil.rmtree(d2, ignore_errors=True)

        # unlisted + invalid
        reports["extra"] = base("extra")
        reports["seat0"] = "no verdict here"
        make_run(tmp, reports, redteam=["redteam-bear"], overlays=["cro"],
                 voting=["seat0", "seat1", "seat2", "seat3", "seat4", "noedge"])
        lint = verdicts.lint_run(tmp)
        check("unlisted warning", any("unlisted seat: extra" in w for w in lint["warnings"]))
        check("invalid seat", lint["seats"]["seat0"]["status"] == "invalid" and lint["status"] == "invalid")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_quorum():
    tmp = tempfile.mkdtemp()
    try:
        reports = {s: base(s) for s in vocab.CORE_SIX if s != "trade-historian"}
        reports["extra1"] = base("extra1")
        make_run(tmp, reports, voting=list(vocab.CORE_SIX) + ["extra1"])
        lint = verdicts.lint_run(tmp)
        check("quorum fails w/ missing core", lint["quorum"] is False and lint["status"] == "degraded", str(lint["status"]))
        check("missing seat status", lint["seats"]["trade-historian"]["status"] == "missing")
        check("lint --strict exit 1", subprocess.run([sys.executable, "verdicts.py", "lint", tmp, "--strict"],
                                                     cwd=TOOLS, capture_output=True).returncode == 1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_simulated_and_digest():
    tmp = tempfile.mkdtemp()
    try:
        make_run(tmp, {"a": base("a"), "b": base("b", stance="AVOID")}, mode="simulated")
        t = verdicts.tally_run(tmp)
        check("simulated tally null", t["tally"] is None and t["label"] == "simulated: no vote tally"
              and len(t["rows"]) == 2 and "simulated" in t["markdown"])
        with open(os.path.join(tmp, "THESIS.md"), "w", encoding="utf-8") as fh:
            fh.write("# Thesis\nall seats voted.\n")
        lint = verdicts.lint_run(tmp)
        check("simulated THESIS lint error", lint["status"] == "invalid" and lint.get("errors"))
        with open(os.path.join(tmp, "THESIS.md"), "w", encoding="utf-8") as fh:
            fh.write("# Thesis\nThis is a Simulated committee.\n")
        check("simulated THESIS ok", verdicts.lint_run(tmp)["status"] == "ok")
        with open(os.path.join(tmp, "SHARED_DIGEST.md"), "w", encoding="utf-8") as fh:
            fh.write("facts. see DEC-20261111-100000; HALT-ADDS in force\n")
        w = verdicts.lint_run(tmp)["warnings"]
        check("digest warning", any(x.startswith("digest is not facts-only") and "HALT-ADDS" in x for x in w), str(w))
        with open(os.path.join(tmp, "SHARED_DIGEST.md"), "w", encoding="utf-8") as fh:
            fh.write("price 10, pe 20\n")
        check("clean digest no warning", not verdicts.lint_run(tmp)["warnings"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_schema2_and_dispersion():
    v = verdicts.validate_verdict
    check("schema 2 LONG without p_thesis fails", any("p_thesis" in e for e in v(base(schema=2), "fundamental")))
    check("schema 2 LONG with p_thesis passes", v(base(schema=2, p_thesis=0.6), "fundamental") == [])
    check("schema 1 without p_thesis still passes", v(base(), "fundamental") == [])
    check("schema 2 NEUTRAL needs no p_thesis", v(base(schema=2, stance="NEUTRAL"), "fundamental") == [])
    check("schema 2 red-team pass needs no p_thesis",
          v(base("redteam-bear", schema=2, round=2, stance="AVOID"), "redteam-bear") == [])
    check("p_thesis as a percent fails", any("0-1" in e for e in v(base(schema=2, p_thesis=60), "fundamental")))
    check("schema 3 fails", any("schema must be" in e for e in v(base(schema=3, p_thesis=.5), "fundamental")))
    ok = {"p25": 135, "p50": 154, "p75": 170}
    check("fair_value_range ok", v(base(schema=2, p_thesis=.6, fair_value_range=ok), "fundamental") == [])
    check("fair_value_range descending fails",
          any("ascending" in e for e in v(base(schema=2, p_thesis=.6, fair_value_range={"p25": 170, "p50": 154, "p75": 135}), "f")))
    check("fair_value_range missing key fails",
          any("fair_value_range" in e for e in v(base(schema=2, p_thesis=.6, fair_value_range={"p25": 1}), "f")))
    check("quartiles of 1..5", verdicts._quartiles([5, 1, 3, 2, 4]) == {"n": 5, "median": 3.0, "p25": 2.0, "p75": 4.0})
    check("quartiles interpolate", verdicts._quartiles([0.0, 1.0]) == {"n": 2, "median": 0.5, "p25": 0.25, "p75": 0.75})
    check("quartiles of nothing", verdicts._quartiles([]) is None)

    tmp = tempfile.mkdtemp()
    try:
        reports = {
            "a": base("a", schema=2, stance="LONG", p_thesis=0.7, fair_value=150, fair_value_range={"p25": 130, "p50": 150, "p75": 170}),
            "b": base("b", schema=2, stance="LONG", p_thesis=0.6, fair_value=140),
            "c": base("c", schema=2, stance="AVOID", p_thesis=0.8, fair_value=100),      # P(outperform) = 0.2
            "d": base("d", schema=2, stance="NEUTRAL", fair_value=120),
            "e": base("e", schema=2, stance="LONG", p_thesis=0.9, fair_value=900, currency="USD"),
            "cro": base("cro", schema=2, stance="NEUTRAL", overlay={"kind": "cro", "adjustment": "HALT-ADDS"}),
        }
        make_run(tmp, reports, overlays=["cro"])
        t = verdicts.tally_run(tmp)
        d = t["dispersion"]
        # P(outperform): a .7, b .6, c 1-.8=.2, e .9 -> sorted .2 .6 .7 .9 -> median .65
        check("dispersion: AVOID p flips onto the outperform axis",
              d["p_outperform"]["n"] == 4 and d["p_outperform"]["median"] == 0.65, str(d["p_outperform"]))
        # EUR fair values: 150 (range p50), 140, 100, 120 -> median 130; the USD seat is left out
        check("dispersion: fair value pooled in the majority currency only",
              d["fair_value"]["currency"] == "EUR" and d["fair_value"]["n"] == 4 and d["fair_value"]["median"] == 130.0
              and d["fair_value"]["excluded_other_currency"] == 1, str(d["fair_value"]))
        check("dispersion: overlay seats are not pooled", all(r != "cro" for r in ["x"]) and d["p_outperform"]["n"] == 4)
        check("tally markdown leads with median + IQR and the independence note",
              "Median P(outperform) 0.65" in t["markdown"] and "Median fair value 130 EUR" in t["markdown"]
              and "independent views" in t["markdown"])
        check("independence note never claims a vote count", "not as a vote count" in d["independence_note"])
        check("split flag unchanged by schema 2", t["directional"] == {"long": 3, "against": 1} and t["split_flag"] is False)

        # anchors in the digest
        with open(os.path.join(tmp, "SHARED_DIGEST.md"), "w", encoding="utf-8") as fh:
            fh.write("price 131. analyst_target_mean 160; Street PT $165. consensus EPS 7.2\n")
        w = verdicts.lint_run(tmp)["warnings"]
        check("digest street-anchor warning", any("street anchor" in x and "analyst_target" in x for x in w), str(w))
        with open(os.path.join(tmp, "SHARED_DIGEST.md"), "w", encoding="utf-8") as fh:
            fh.write("price 131. consensus EPS 7.2, 14 upward revisions. capacity target 5 GW by 2028\n")
        check("estimates and operating targets are not anchors", not verdicts.lint_run(tmp)["warnings"])

        # THESIS template sections: only enforced on manifest schema 2
        with open(os.path.join(tmp, "THESIS.md"), "w", encoding="utf-8") as fh:
            fh.write("# T\n## 0. Snapshot\n## 3. CIO hard call\n")
        check("schema-1 run: template sections not required", not verdicts.lint_run(tmp)["warnings"])
        mp = os.path.join(tmp, "run_manifest.json")
        man = json.load(open(mp, encoding="utf-8"))
        man["schema"] = 2
        json.dump(man, open(mp, "w", encoding="utf-8"))
        w = verdicts.lint_run(tmp)["warnings"]
        check("schema-2 run: missing sections are named",
              any("Decision card" in x and "Outside view" in x and "Pre-mortem" in x and "What changed" in x for x in w), str(w))
        with open(os.path.join(tmp, "THESIS.md"), "w", encoding="utf-8") as fh:
            fh.write("# T\n## Decision card\n## 1b. Outside view\n## 5. Red team\n### Pre-mortem\n"
                     "## 7b. What changed since the last run on this name\n")
        check("schema-2 run: full template passes", not verdicts.lint_run(tmp)["warnings"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    orch = open(os.path.join(ROOT, "ORCHESTRATOR.md"), encoding="utf-8").read()
    tpl = orch[orch.index("## THESIS.md template"):]
    check("ORCHESTRATOR template carries every linted section",
          all(x in tpl for x in verdicts.THESIS_SECTIONS), str(verdicts.THESIS_SECTIONS))
    contract = open(os.path.join(ROOT, "agents", "_VERDICT_CONTRACT.md"), encoding="utf-8").read()
    ex, err = verdicts.extract_verdict(contract)
    check("contract's worked example is a valid schema-2 verdict",
          err is None and ex["schema"] == 2 and ex["p_thesis"] == 0.6
          and verdicts.validate_verdict(ex, "fundamental") == [], str(err))


def test_scaffold():
    made = os.path.join(ROOT, "theses", "2099-01-02-VERDTEST")
    shutil.rmtree(made, ignore_errors=True)
    try:
        r = subprocess.run([sys.executable, "run_scaffold.py", "VERDTEST", "2099-01-02",
                            "--type", "deep-dive", "--profile", "lite", "--mode", "simulated"],
                           cwd=TOOLS, capture_output=True, text=True)
        p = os.path.join(made, "run_manifest.json")
        ok = r.returncode == 0 and os.path.isfile(p)
        m = json.load(open(p, encoding="utf-8")) if ok else {}
        check("scaffold writes manifest", ok and m.get("schema") == 2 and m["run_id"] == "VERDTEST"
              and m["date"] == "2099-01-02" and m["request_type"] == "deep-dive"
              and m["profile"] == "lite" and m["mode"] == "simulated" and m["status"] == "open"
              and m["roster"] == {"voting": [], "overlays": [], "redteam": [], "core": []} and m["dec_id"] is None)
        check("scaffold manifest lints", verdicts.lint_run(made)["status"] == "ok")
    finally:
        shutil.rmtree(made, ignore_errors=True)
    r = subprocess.run([sys.executable, "run_scaffold.py", "VERDTEST", "2099-01-02"], cwd=TOOLS,
                       capture_output=True, text=True)
    m = json.load(open(os.path.join(made, "run_manifest.json"), encoding="utf-8")) if r.returncode == 0 else {}
    check("scaffold defaults", m.get("mode") == "committee" and m.get("profile") == "standard"
          and m.get("request_type") is None)
    check("scaffold manifest carries symbol + created_utc",
          m.get("symbol") == "VERDTEST" and str(m.get("created_utc", "")).endswith("Z"))
    import prompt_version
    check("scaffold manifest records prompt_sha",
          m.get("prompt_sha") == prompt_version.prompt_sha()
          and verdicts.lint_run(made)["status"] == "ok", str(m.get("prompt_sha")))
    shutil.rmtree(made, ignore_errors=True)
    r = subprocess.run([sys.executable, "run_scaffold.py", "VERDTEST", "2099-01-02", "--model", "claude-opus-5-5"],
                       cwd=TOOLS, capture_output=True, text=True)
    m = json.load(open(os.path.join(made, "run_manifest.json"), encoding="utf-8")) if r.returncode == 0 else {}
    check("scaffold --model lands in the manifest", m.get("model") == "claude-opus-5-5")
    check("scaffold without --source records null", "source" in m and m["source"] is None)
    shutil.rmtree(made, ignore_errors=True)
    r = subprocess.run([sys.executable, "run_scaffold.py", "VERDTEST", "2099-01-02", "--source", "screen"],
                       cwd=TOOLS, capture_output=True, text=True)
    m = json.load(open(os.path.join(made, "run_manifest.json"), encoding="utf-8")) if r.returncode == 0 else {}
    check("scaffold --source lands in the manifest", m.get("source") == "screen" and verdicts.lint_run(made)["status"] == "ok")
    shutil.rmtree(made, ignore_errors=True)
    r = subprocess.run([sys.executable, "run_scaffold.py", "VERDTEST", "2099-01-02", "--source", "telepathy"],
                       cwd=TOOLS, capture_output=True, text=True)
    check("scaffold bad --source rejected, nothing created", r.returncode != 0 and not os.path.isdir(made))
    shutil.rmtree(made, ignore_errors=True)
    r = subprocess.run([sys.executable, "run_scaffold.py", "VERDTEST", "2099-01-02"], cwd=TOOLS,
                       capture_output=True, text=True, env=dict(os.environ, COMMITTEE_MODEL="claude-fable-5-2"))
    m = json.load(open(os.path.join(made, "run_manifest.json"), encoding="utf-8")) if r.returncode == 0 else {}
    check("scaffold falls back to env COMMITTEE_MODEL", m.get("model") == "claude-fable-5-2")
    shutil.rmtree(made, ignore_errors=True)

    import run_scaffold as rs
    tmp = tempfile.mkdtemp(prefix="scaf_")
    os.environ["DEC_NOW"] = "2099-01-02T23:58:00Z"
    try:
        a = rs.scaffold("ENR.DE", root=tmp)
        check("scaffold keeps the Yahoo symbol and uses the UTC date",
              os.path.basename(a["run_dir"]) == "2099-01-02-ENR.DE" and "collision" not in a)
        check("scaffold creates sources/", os.path.isdir(os.path.join(tmp, "2099-01-02-ENR.DE", "sources")))
        b = rs.scaffold("ENR.DE", root=tmp)
        check("second run same day gets -HHMM, not a silent reuse",
              os.path.basename(b["run_dir"]) == "2099-01-02-ENR.DE-2358" and "collision" in b)
        c = rs.scaffold("ENR.DE", root=tmp)
        check("third run same minute still gets its own folder",
              os.path.basename(c["run_dir"]) == "2099-01-02-ENR.DE-2359")
        d = rs.scaffold("ENR.DE", root=tmp, reuse=True)
        check("--reuse re-enters the original folder",
              os.path.basename(d["run_dir"]) == "2099-01-02-ENR.DE" and d["created"] == [])
        mb = json.load(open(os.path.join(tmp, "2099-01-02-ENR.DE-2358", "run_manifest.json"), encoding="utf-8"))
        check("collision manifest records its folder", mb.get("folder") == "2099-01-02-ENR.DE-2358")
        check("-HHMM folder still matches the ticker", prior_context.run_matches("2099-01-02-ENR.DE-2358", "ENR"))
        for bad in ("../x", "a/b", ".hidden", "A B", "", "x" * 80):
            try:
                rs.scaffold(bad, root=tmp)
                check(f"scaffold rejects {bad!r}", False)
            except ValueError:
                check(f"scaffold rejects {bad!r}", True)
        try:
            rs.scaffold("OK", "11-12-2026", root=tmp)
            check("scaffold rejects a non-ISO date", False)
        except ValueError:
            check("scaffold rejects a non-ISO date", True)
    finally:
        os.environ.pop("DEC_NOW", None)
        shutil.rmtree(tmp, ignore_errors=True)


def make_dated(parent, name, reports, texts=None, **kw):
    """make_run inside parent/<name> (so the folder date decides strictness); returns the run dir."""
    d = os.path.join(parent, name)
    os.makedirs(d, exist_ok=True)
    make_run(d, reports, **kw)
    for fn, body in (texts or {}).items():
        with open(os.path.join(d, fn), "w", encoding="utf-8") as fh:
            fh.write(body)
    return d


def edit_manifest(d, **top):
    mp = os.path.join(d, "run_manifest.json")
    man = json.load(open(mp, encoding="utf-8"))
    man.update(top)
    json.dump(man, open(mp, "w", encoding="utf-8"))
    return man


def kinds(lint):
    return [x["kind"] for x in lint.get("error_details", [])]


def test_fv_method_dedupe():
    tmp = tempfile.mkdtemp()
    try:
        def s2(seat, fv, m, **kw):
            return base(seat, schema=2, p_thesis=0.6, fair_value=fv, fv_method=m, **kw)
        reports = {"a": s2("a", 158.19, "three_stage_dcf"), "b": s2("b", 158.5, "three_stage_dcf"),
                   "c": s2("c", 200, "three_stage_dcf"), "d": s2("d", 120, "comps"), "e": s2("e", 130, None)}
        make_run(tmp, reports, voting=["b", "a", "c", "d", "e"])
        t = verdicts.tally_run(tmp)
        fv = t["dispersion"]["fair_value"]
        check("dedupe drops same method within 1%, keeps first by roster order",
              fv["duplicates_dropped"] == [{"seat": "a", "same_as": "b", "fv_method": "three_stage_dcf"}], str(fv))
        check("dedupe: median over counted seats", fv["n"] == 4 and fv["median"] == 144.25, str(fv))
        check("distinct_methods counts unspecified once and flags it",
              fv["distinct_methods"] == 3 and any("e: no fv_method" in n for n in fv["notes"]), str(fv))
        check("effective_n object", t["effective_n"] == {"voting_seats": 5, "distinct_fv_methods": 3, "model_families": 1,
                                                         "notes": ["all seats one model family"]}, str(t["effective_n"]))
        check("tally markdown states effective n",
              "Effective n: 5 voting seats, 3 distinct fair-value methods, 1 model family." in t["markdown"])
        man = edit_manifest(tmp)
        man["roster"]["models"] = {"a": "claude-opus-4", "b": "claude-sonnet-5", "c": "gpt-5",
                                   "d": "gemini-2.5-pro", "e": "gpt-5"}
        json.dump(man, open(os.path.join(tmp, "run_manifest.json"), "w", encoding="utf-8"))
        check("model_families from roster.models", verdicts.tally_run(tmp)["effective_n"]["model_families"] == 3)
        reports = {"a": s2("a", 100, "dcf"), "b": s2("b", 105, "dcf"), "c": s2("c", 100, None), "d": s2("d", 100, None)}
        os.remove(os.path.join(tmp, "reports", "e.md"))
        make_run(tmp, reports)
        fv = verdicts.tally_run(tmp)["dispersion"]["fair_value"]
        check("no dedupe beyond 1% or without fv_method", fv["n"] == 4 and fv["duplicates_dropped"] == [], str(fv))
        check("fv_method validation", verdicts.validate_verdict(base(fv_method="epv"), "x") == []
              and verdicts.validate_verdict(base(fv_method="other:peg_ratio"), "x") == []
              and any("fv_method" in e for e in verdicts.validate_verdict(base(fv_method="Magic"), "x")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_strict_lint():
    tmp = tempfile.mkdtemp()
    try:
        good = {"a": base("a", fv_method="dcf"), "b": base("b", fv_method="epv")}
        # item 2: leaks and missing THESIS sections are errors for strict runs, warnings for old ones
        for name, strict in (("2026-11-13-T", True), ("2026-11-12-T", False), ("T", False)):
            d = make_dated(tmp, name, good, {"SHARED_DIGEST.md": "see DEC-20261111-100000; price target 5\n",
                                             "THESIS.md": "# T\n"})
            edit_manifest(d, schema=2)
            lint = verdicts.lint_run(d)
            if strict:
                check("strict: digest leaks and missing sections are errors",
                      lint["status"] == "invalid" and {"digest_leak", "thesis_sections"} <= set(kinds(lint)), str(lint))
            else:
                check(f"{name}: leaks stay warnings", lint["status"] == "ok" and len(lint["warnings"]) == 3, str(lint))
        # item 1 (strict): a voting seat with a fair value must name its method
        d = make_dated(tmp, "2026-11-14-M", {"a": base("a"), "b": base("b", fv_method="dcf")})
        lint = verdicts.lint_run(d)
        check("strict: fair value without fv_method fails",
              lint["seats"]["a"]["status"] == "invalid" and lint["seats"]["b"]["status"] == "ok", str(lint["seats"]))
        # item 3: round-1 isolation
        bad = {"a": report_text(base("a", fv_method="dcf")).replace(
                   "body", "Per HOUSE_VIEW the book is full; see reports/b.md and b's fair value."),
               "b": base("b", fv_method="dcf"),
               "cro": report_text(base("cro", overlay={"kind": "cro", "adjustment": "CLEAR"})).replace(
                   "body", "HOUSE_VIEW says HALT-ADDS")}
        d = make_dated(tmp, "2026-11-14-I", bad, overlays=["cro"])
        lint = verdicts.lint_run(d)
        iso = [x for x in lint["error_details"] if x["kind"] == "round1_isolation"]
        pats = {x["pattern"] for x in iso}
        check("round1_isolation flags HOUSE_VIEW, seat path, seat verdict",
              {"HOUSE_VIEW", "reports/b.md", "b's verdict"} <= pats and lint["status"] == "invalid", str(pats))
        check("isolation error names seat and excerpt", iso and all(x["seat"] == "a" and x["excerpt"] for x in iso))
        check("overlay seats are exempt from isolation", all(x.get("seat") != "cro" for x in iso))
        check("old runs: no isolation lint", verdicts.lint_run(d, strict=False)["status"] == "ok")
        hv = verdicts.isolation_violations(
            "a", "HALT-ADDS applies; cluster cap hit; DEC-2026; our book is at 46% NAV in AI", ["a", "b"])
        check("isolation: book-limit language and DEC ids",
              {h["pattern"] for h in hv} == {"book-limit language", "DEC id"}, str(hv))
        clean = verdicts.isolation_violations(
            "value", "Order book depth; book-to-bill 1.2; value stocks. The growth rate is 8%. Target 3% NAV position.",
            ["value", "growth", "factor"])
        check("isolation: generic words do not trip", clean == [], str(clean))
        # a portfolio-action run: the book is the subject, so book inputs are allowed, the rest is not
        pa = verdicts.isolation_violations(
            "a", "portfolio_context.json shows AI at 46% NAV of our book; size_book says 1.5%; see HOUSE_VIEW.md; DEC-2026",
            ["a", "b"], book_is_subject=True)
        check("isolation: portfolio-action exempts book inputs only",
              {h["pattern"] for h in pa} == {"HOUSE_VIEW", "DEC id"}, str(pa))
        # item 4: simulated runs must say so and not show committee stats
        sim = {"a": base("a", fv_method="dcf"), "b": base("b", fv_method="epv")}
        tail = "## Decision card\n## Outside view\n### Pre-mortem\n## What changed\n"
        ok_t = "# T\n\n> Simulated committee (single agent). Seats are lenses.\n\n" + tail
        d = make_dated(tmp, "2026-11-14-S", sim, {"THESIS.md": ok_t}, mode="simulated")
        edit_manifest(d, schema=2)
        check("strict simulated: labelled thesis passes", verdicts.lint_run(d)["status"] == "ok", str(verdicts.lint_run(d)))
        for label, line in (("unlabelled", None), ("median P", "median P 0.6"), ("IQR", "IQR 0.5-0.6"),
                            ("7 of 9 LONG", "7 of 9 LONG"), ("10/2 split", "a 10/2 split"), ("7:2", "the vote was 7:2")):
            body = "# T\n\nsimulated.\n" + tail if line is None else ok_t + line + "\n"
            open(os.path.join(d, "THESIS.md"), "w", encoding="utf-8").write(body)
            check(f"simulated_presented_as_committee: {label}",
                  "simulated_presented_as_committee" in kinds(verdicts.lint_run(d)))
        open(os.path.join(d, "THESIS.md"), "w", encoding="utf-8").write(
            ok_t + "Filed at 10:30 on 12:15 UTC; 3 of 4 gates passed.\n")
        check("simulated: times and gate counts are not vote ratios", verdicts.lint_run(d)["status"] == "ok")
        runs_root = os.path.join(ROOT, "theses")
        real = None
        if os.path.isdir(runs_root):
            for name in sorted(os.listdir(runs_root)):
                cand = os.path.join(runs_root, name)
                if not os.path.isdir(cand):
                    continue
                m = _run_manifest(cand)
                schema = m.get("schema") if isinstance(m, dict) else None
                if (isinstance(schema, int) and not isinstance(schema, bool)
                        and m.get("mode") == "simulated"):
                    real = cand
                    break
        if real:
            forced = verdicts.lint_run(real, strict=True)
            check("real simulated thesis trips the simulated check when forced strict",
                  "simulated_presented_as_committee" in kinds(forced), str(kinds(forced)))
            check("real simulated is not strict by date", verdicts.lint_run(real)["status"] == "ok")
        # item 5: no manifest
        d = os.path.join(tmp, "2026-11-15-N")
        os.makedirs(os.path.join(d, "reports"))
        res = verdicts.lint_run(d)
        check("strict: reports/ without a manifest is an error",
              res["status"] == "invalid" and res["errors"] == ["no run_manifest.json"])
        d = os.path.join(tmp, "2026-12-20-H")
        os.makedirs(os.path.join(d, "reports"))
        json.dump({"run_id": "H", "mode": "simulated"}, open(os.path.join(d, "run_manifest.json"), "w"))
        check("new run: a hand-written manifest is an error, not legacy", kinds(verdicts.lint_run(d)) == ["bad_manifest"],
              str(verdicts.lint_run(d)))
        d = os.path.join(tmp, "2026-12-19-H")
        os.makedirs(os.path.join(d, "reports"))
        json.dump({"run_id": "H"}, open(os.path.join(d, "run_manifest.json"), "w"))
        check("the same manifest up to the cutoff stays legacy-skipped", verdicts.lint_run(d)["status"] == "legacy-skipped")
        d2 = os.path.join(tmp, "2026-11-10-N")
        os.makedirs(os.path.join(d2, "reports"))
        check("old folder without a manifest still legacy-skipped", verdicts.lint_run(d2)["status"] == "legacy-skipped")
        d3 = os.path.join(tmp, "2026-11-15-empty")
        os.makedirs(d3)
        check("strict folder without reports/ stays legacy-skipped", verdicts.lint_run(d3)["status"] == "legacy-skipped")
        # item 6: deep + simulated
        d = make_dated(tmp, "2026-11-16-D", sim, mode="simulated")
        edit_manifest(d, profile="deep")
        check("strict: deep + simulated is an error", "deep_simulated" in kinds(verdicts.lint_run(d)))
        check("old run: deep + simulated allowed", "deep_simulated" not in kinds(verdicts.lint_run(d, strict=False)))
        import run_scaffold as rs
        try:
            rs.scaffold("DEEPSIM", "2099-01-03", profile="deep", mode="simulated", root=tmp)
            check("scaffold refuses deep + simulated", False)
        except ValueError as e:
            check("scaffold refuses deep + simulated",
                  "standard" in str(e) and not os.path.exists(os.path.join(tmp, "2099-01-03-DEEPSIM")))
        r = subprocess.run([sys.executable, "run_scaffold.py", "DEEPSIM", "2099-01-03", "--profile", "deep",
                            "--mode", "simulated"], cwd=TOOLS, capture_output=True, text=True)
        check("scaffold CLI: JSON error, exit 1",
              r.returncode == 1 and "error" in json.loads(r.stdout.strip().splitlines()[-1]))
        # item 8: round 2 follows the manifest, not the red-team trio
        d = make_dated(tmp, "2026-11-17-R", {"a": base("a", fv_method="dcf"), "b": base("b", fv_method="epv"),
                                            "redteam-bear": base("redteam-bear", round=2, stance="AVOID")},
                       redteam=["redteam-bear"])
        lint = verdicts.lint_run(d)
        check("lean round 2: one red-team seat is enough",
              lint["status"] == "ok" and "redteam-bull" not in lint["seats"], str(lint))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_quorum_core_from_manifest():
    tmp = tempfile.mkdtemp()
    try:
        reports = {s: base(s) for s in ("a", "b", "c", "d", "e")}
        reports["e"] = "no verdict"
        make_run(tmp, reports, voting=list("abcde"))
        man = edit_manifest(tmp)
        check("no roster.core: legacy core six (4/5 valid holds)", verdicts.lint_run(tmp)["quorum"] is True)
        man["roster"]["core"] = []
        edit_manifest(tmp, roster=man["roster"])
        check("empty roster.core means legacy", verdicts.lint_run(tmp)["quorum"] is True)
        man["roster"]["core"] = ["a", "e"]
        edit_manifest(tmp, roster=man["roster"])
        check("roster.core seat invalid -> quorum fails", verdicts.lint_run(tmp)["quorum"] is False)
        man["roster"]["core"] = ["a", "b"]
        edit_manifest(tmp, roster=man["roster"])
        check("roster.core seats valid -> quorum holds", verdicts.lint_run(tmp)["quorum"] is True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_manifest(run_dir):
    try:
        with open(os.path.join(run_dir, "run_manifest.json"), encoding="utf-8") as fh:
            m = json.load(fh)
    except (OSError, ValueError):
        return None
    return m if isinstance(m, dict) else None


def test_real_runs_unchanged():
    """Captured before the strictness change: any historical runs present lint and tally as before."""
    base = os.path.join(ROOT, "theses")
    if not os.path.isdir(base):
        return
    legacy = simulated = None
    for name in sorted(os.listdir(base)):
        run_dir = os.path.join(base, name)
        if not os.path.isdir(run_dir):
            continue
        m = _run_manifest(run_dir)
        schema = m.get("schema") if isinstance(m, dict) else None
        if legacy is None and not (isinstance(schema, int) and not isinstance(schema, bool)):
            legacy = run_dir
        if (simulated is None and isinstance(schema, int) and not isinstance(schema, bool)
                and m.get("mode") == "simulated"):
            simulated = run_dir
        if legacy and simulated:
            break
    if legacy:
        check("regression legacy lint", verdicts.lint_run(legacy) == {"status": "legacy-skipped", "run_dir": legacy})
        check("regression legacy tally", verdicts.tally_run(legacy)["status"] == "legacy-skipped")
    if simulated:
        lint = verdicts.lint_run(simulated)
        check("regression simulated lint", lint["status"] == "ok" and lint["mode"] == "simulated" and lint["quorum"] is True
              and "errors" not in lint and not lint["warnings"] and "strict" not in lint, str(lint["status"]))
        t = verdicts.tally_run(simulated)
        reports_dir = os.path.join(simulated, "reports")
        n_reports = len([f for f in os.listdir(reports_dir) if f.endswith(".md")]) if os.path.isdir(reports_dir) else 0
        check("regression simulated tally", t["status"] == "ok" and t["tally"] is None
              and t["label"] == "simulated: no vote tally" and len(t["rows"]) == n_reports,
              f"{len(t['rows'])} rows")

if __name__ == "__main__":
    test_vocab()
    test_extract_validate()
    test_legacy()
    test_committee()
    test_quorum()
    test_simulated_and_digest()
    test_schema2_and_dispersion()
    test_scaffold()
    test_fv_method_dedupe()
    test_strict_lint()
    test_quorum_core_from_manifest()
    test_real_runs_unchanged()
    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall verdict tests passed")
    sys.exit(1 if FAILURES else 0)
