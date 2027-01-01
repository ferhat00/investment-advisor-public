"""Offline tests for tools/universe_screen.py (G-14b). Invented tickers and numbers; no network.
Run: python tests/test_universe_screen.py
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import universe_screen as us  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


NAMES = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
UNI = {t: {"region": "US"} for t in NAMES}


def fdata(vals):
    """Factor dict per name: strength s drives momentum / fcf yield / roe / growth; vol constant."""
    return {t: {"momentum_12_1_pct": s, "value__fcf_yield_pct": s, "quality__roe_pct": s,
                "growth__rev_pct": s, "vol_ann_pct": 20.0} for t, s in vals.items()}


def qdata(vals):
    return {t: {"ticker": t, "gp_to_assets": s, "cash_op_to_assets": s, "roe": s, "roce": s,
                "neg_leverage": -0.1, "neg_net_issuance": 0.0} for t, s in vals.items()}


STRENGTH = {"AAA": 6, "BBB": 5, "CCC": 4, "DDD": 3, "EEE": 2, "FFF": 1}


def test_zscore():
    z = us.zscore({"a": 1, "b": 2, "c": 3})
    check("zscore: mean zero", abs(sum(z.values())) < 1e-9, str(z))
    vals = {f"n{i}": 0.0 for i in range(20)}
    vals["big"] = 1000.0
    z = us.zscore(vals)
    check("zscore: winsorised at +3", z["big"] == 3.0 and max(abs(v) for v in z.values()) <= 3.0, str(z["big"]))
    check("zscore: <3 names -> empty", us.zscore({"a": 1, "b": 2}) == {})
    check("zscore: skips None/NaN",
          set(us.zscore({"a": 1, "b": 2, "c": 3, "d": None, "e": float("nan")})) == {"a", "b", "c"})
    check("zscore: constant -> zeros", set(us.zscore({"a": 1, "b": 1, "c": 1}).values()) == {0.0})


def test_blend():
    check("blend: 50/50", us.blend(2.0, 1.0) == 1.5)
    check("blend: custom weights", us.blend(2.0, 1.0, {"factor": 1.0, "quality": 0.0}) == 2.0)


def test_rank_and_queue():
    res = us.build(UNI, held={"AAA"}, top=2, asof="2026-11-17", factor_data=fdata(STRENGTH),
                   quality_data=qdata(STRENGTH))
    order = [r["ticker"] for r in res["ranked"]]
    check("rank: strongest first", order == NAMES, str(order))
    check("rank: numbers 1..n", [r["rank"] for r in res["ranked"]] == [1, 2, 3, 4, 5, 6])
    top = res["ranked"][0]
    check("rank: score is blend", abs(top["screen_score"] - (0.5 * top["factor_z"] + 0.5 * top["quality_z"])) < 0.01)
    check("held: flagged in ranking", next(r for r in res["ranked"] if r["ticker"] == "AAA")["held"] is True
          and res["ranked"][1]["held"] is False)
    q = [x["ticker"] for x in res["queue"]]
    check("queue: top N not held", q == ["BBB", "CCC"], str(q))
    check("queue: status queued + reason", all(x["status"] == "queued" and set(x["reason"]) == {"factor_z", "quality_z"}
                                              for x in res["queue"]))
    one = us.build(UNI, top=1, factor_data=fdata(STRENGTH), quality_data=qdata(STRENGTH))
    check("top-N: top=1", len(one["queue"]) == 1)
    check("coverage: full", res["coverage"] == {"scored": 6, "universe": 6, "pct": 100.0}, str(res["coverage"]))
    check("weights reported", res["weights"] == {"factor": 0.5, "quality": 0.5})


def test_missing_data():
    fd = fdata(STRENGTH)
    qd = qdata(STRENGTH)
    del qd["FFF"]
    fd["EEE"] = {"error": "boom"}
    res = us.build(UNI, factor_data=fd, quality_data=qd)
    scored = {r["ticker"] for r in res["ranked"]}
    check("missing: dropped names not ranked", scored == {"AAA", "BBB", "CCC", "DDD"}, str(scored))
    check("missing: gaps recorded", any("FFF" in g for g in res["gaps"]) and any("EEE" in g for g in res["gaps"]),
          str(res["gaps"]))
    check("missing: coverage", res["coverage"]["scored"] == 4 and res["coverage"]["universe"] == 6)

    def boom(t):
        raise RuntimeError("no data")
    res = us.build(UNI, fetch_factors=boom, fetch_quality=boom)
    check("fetch failure: no crash, empty ranking, gaps",
          res["ranked"] == [] and res["queue"] == [] and len(res["gaps"]) >= 12 and res["coverage"]["scored"] == 0)


def test_injected_fetch():
    res = us.build(UNI, fetch_factors=lambda t: fdata(STRENGTH)[t], fetch_quality=lambda t: qdata(STRENGTH)[t])
    check("injected fetchers used", [r["ticker"] for r in res["ranked"]] == NAMES)


def test_held_set():
    book = {"rows": [{"ticker": "SU", "yahoo": "su.pa"}, {"ticker": "NVDA"}, {"ticker": None}]}
    check("held_set: yahoo preferred, ticker fallback, upper", us.held_set(book) == {"SU.PA", "NVDA"},
          str(us.held_set(book)))


def test_audit_and_universe():
    res = us.build(UNI, top=3, factor_data=fdata(STRENGTH), quality_data=qdata(STRENGTH))
    with tempfile.TemporaryDirectory() as d:
        path = us.write_audit(res, d)
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
    keys = set()

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                keys.add(k.lower())
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(loaded)
    bad = [k for k in keys if any(w in k for w in ("price", "qty", "quantity", "nav", "amount", "value", "gbp"))]
    check("audit: no price/quantity keys", not bad, str(bad))
    check("audit: filename by asof", os.path.basename(path) == f"universe_screen-{res['asof']}.json")
    check("render: text", "Queue" in us.render(loaded))

    uni, _ = us.load_universe(us.DEFAULT_UNIVERSE)
    with open(us.DEFAULT_UNIVERSE, encoding="utf-8") as fh:
        raw = fh.read()
    dup = []

    def pairs(ps):
        ks = [k for k, _ in ps]
        dup.extend(k for k in set(ks) if ks.count(k) > 1)
        return dict(ps)
    d = json.loads(raw, object_pairs_hook=pairs)
    check("universe.json: parses, no duplicate tickers", len(uni) > 100 and not dup, f"n={len(uni)} dup={dup}")
    check("universe.json: every name has a region", all(m.get("region") for m in uni.values()))
    check("universe.json: doc, reviewed, isa_note", all(k in d for k in ("_doc", "reviewed", "isa_note", "exclude")))


def test_cli():
    p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "universe_screen.py")], capture_output=True,
                       text=True, encoding="utf-8")
    check("cli: no args exits non-zero", p.returncode != 0 and "Traceback" not in p.stderr, f"rc={p.returncode}")


for fn in (test_zscore, test_blend, test_rank_and_queue, test_missing_data, test_injected_fetch, test_held_set,
           test_audit_and_universe, test_cli):
    fn()
print(f"\n{'FAILED: ' + ', '.join(FAILURES) if FAILURES else 'all passed'}")
sys.exit(1 if FAILURES else 0)
