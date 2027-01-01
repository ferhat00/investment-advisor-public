"""Offline tests for tools/cluster_stress.py (Euler expected-shortfall share) and tools/run_cost.py.

No network: the pure core is fed the prices behind a synthetic returns matrix whose answer is hand-computable.
Run: python tests/test_cluster_stress.py
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import cluster_stress as cs  # noqa: E402
import pack_recipes  # noqa: E402
import run_cost as rc  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def near(a, b, tol=1e-6):
    return a is not None and abs(a - b) <= tol


def synthetic():
    """20 days, A (cluster, 50% NAV), B (30% NAV), 20% cash. Two crash days:
    day 3  A -10%, B -2%  -> R_p = -0.050 - 0.006 = -0.056
    day 7  A  -6%, B -4%  -> R_p = -0.030 - 0.012 = -0.042
    every other day A +1%, B 0 (R_p = +0.005). alpha 0.10 -> 2 tail days."""
    a, b = np.full(20, 0.01), np.zeros(20)
    a[3], b[3] = -0.10, -0.02
    a[7], b[7] = -0.06, -0.04
    return pd.DataFrame({"A": a, "B": b}, index=pd.bdate_range("2026-01-01", periods=20))


def prices(returns):
    """Prices with these returns: each holding at 100 on the day before its first one, none on a NaN day."""
    days = returns.index.insert(0, returns.index[0] - pd.offsets.BDay())
    px = (100 * (1 + returns).cumprod()).reindex(days)
    for c in returns:
        first = px[c].first_valid_index()
        if first is not None:
            px.loc[days[days.get_loc(first) - 1], c] = 100.0
    return px


def test_core():
    df = synthetic()
    r = cs.cluster_es_share(prices(df), {"A": 0.5, "B": 0.3}, {"A"}, alpha=0.10, min_tail=2, min_days=20)
    # ES_p = mean(-0.056, -0.042) = -0.049; A contributes 0.5 * mean(-0.10, -0.06) = -0.040 -> 40/49
    check("ES: book 1-day ES is -4.9%", near(r["book_es_1d_pct"], -4.9, 1e-9), str(r["book_es_1d_pct"]))
    check("ES: cluster share is 0.040 / 0.049 = 81.63%", near(r["es_share_pct"], 81.63, 1e-9), str(r["es_share_pct"]))
    check("weights: 50% of NAV, 62.5% of invested", near(r["weight_pct_nav"], 50.0) and near(r["weight_pct_invested"], 62.5))
    check("tail share exceeds weight: +19.13pp over invested weight", near(r["es_share_minus_weight_pp"], 19.13, 1e-9),
          str(r["es_share_minus_weight_pp"]))
    check("tail days and status ok", r["n_tail_days"] == 2 and r["n_days"] == 20 and r["status"] == "ok", str(r["gaps"]))
    check("days: window and the two tail days with their book returns",
          r["window_start"] == "2026-01-01" and r["window_end"] == "2026-01-28"
          and r["tail_days"] == [{"date": "2026-01-06", "book_return_pct": -5.6},
                                 {"date": "2026-01-12", "book_return_pct": -4.2}],
          str(r.get("tail_days")))
    check("full history: no short-history gaps", r["short_history"] == [], str(r.get("short_history")))
    top = {t["ticker"]: t["es_contribution_share_pct"] for t in r["top_contributors"]}
    check("contributions sum to 100% of ES (A 81.63 + B 18.37)", near(top["A"], 81.63) and near(top["B"], 18.37)
          and near(sum(top.values()), 100.0, 0.02))
    # volatility share by hand-free identity: whole book's shares sum to 100%
    both = cs.cluster_es_share(prices(df), {"A": 0.5, "B": 0.3}, {"A", "B"}, alpha=0.10, min_tail=2, min_days=20)
    check("vol share of the whole book is 100% and tail share is 100%",
          near(both["vol_share_pct"], 100.0, 0.02) and near(both["es_share_pct"], 100.0, 0.02))
    w = pd.Series({"A": 0.5, "B": 0.3})
    rp = df.mul(w, axis=1).sum(axis=1)
    expect = 100 * 0.5 * np.cov(df["A"], rp)[0, 1] / rp.var()
    check("vol share of A matches w*cov(r_A, R_p)/var(R_p)", near(r["vol_share_pct"], round(expect, 2), 0.011),
          f"{r['vol_share_pct']} vs {expect:.2f}")

    # pending names: counted on top of the cluster, reporting only
    rp_ = cs.cluster_es_share(prices(df), {"A": 0.5, "B": 0.3}, {"A"}, alpha=0.10, pending={"B"}, min_tail=2, min_days=20)
    check("pending: share incl pending = 100% when B is the pending name", near(rp_["es_share_pct_incl_pending"], 100.0, 0.02)
          and near(rp_["es_share_pct"], 81.63))

    # degraded: too few tail days / too little history, numbers still returned
    d = cs.cluster_es_share(prices(df), {"A": 0.5, "B": 0.3}, {"A"}, alpha=0.10)
    check("degraded: defaults (12 tail days, 250 days) flag a gap but still report", d["status"] == "degraded"
          and any("tail days" in g for g in d["gaps"]) and any("days of history" in g for g in d["gaps"])
          and d["es_share_pct"] is not None)

    # missing holdings are reported with their weight, never dropped silently
    m = cs.cluster_es_share(prices(df), {"A": 0.5, "B": 0.3, "Z": 0.1}, {"A"}, alpha=0.10, min_tail=2, min_days=20)
    check("missing: Z listed with 10% weight and a gap", m["missing"] == [{"ticker": "Z", "weight_pct_nav": 10.0}]
          and any("without price history" in g for g in m["gaps"]) and near(m["weight_pct_invested"], round(100 * 0.5 / 0.9, 2), 0.01))

    up = cs.cluster_es_share(prices(pd.DataFrame({"A": np.full(20, 0.01)}, index=df.index)), {"A": 1.0}, {"A"}, alpha=0.10, min_tail=2, min_days=20)
    check("no losing days: no tail share, degraded", up["es_share_pct"] is None and up["status"] == "degraded")
    empty = cs.cluster_es_share(pd.DataFrame(), {"A": 1.0}, {"A"})
    check("empty history: degraded, A missing", empty["status"] == "degraded" and empty["missing"])

    s = cs.read_sentence(r)
    check("read: one plain sentence", s.startswith("AI cluster is 50.0% of NAV but 82% of the book's 10% worst-day loss")
          and s.endswith("."), s)
    check("read: names the window and tail days the figures rest on",
          "over 20 days (2026-01-01 to 2026-01-28; tail days 2026-01-06, 2026-01-12)" in s, s)


def test_missing_prices():
    """Intent: a day without a price is never a zero return (INV-94). A short-history holding
    limits the window to the days all priced holdings cover and is reported with its days covered;
    the tail share and book loss name the window and tail days they rest on."""
    # A (50% NAV) has 20 days; B (30% NAV, short history) starts on day 11. The first four days carry
    # A-only losses of -10%, -10%, -8%, -8%, which the old zero-fill counted as book tail days with B flat.
    # Over the common days 11-20 (2026-11-16..2026-11-27), alpha 20% gives 2 tail days:
    #   2026-11-18: R_p = 0.5*(-0.06) + 0.3*(-0.10) = -0.060
    #   2026-11-23: R_p = 0.5*(-0.02) + 0.3*(-0.04) = -0.022
    #   ES = (-0.060 - 0.022)/2 = -0.041 -> -4.1%
    #   B contribution = 0.3 * mean(-0.10, -0.04) = -0.021 -> 0.021 / 0.041 = 51.22% of ES
    idx = pd.bdate_range("2026-11-02", periods=20)
    a = np.full(20, 0.01)
    b = np.full(20, np.nan)
    a[0], a[1], a[2], a[3] = -0.10, -0.10, -0.08, -0.08
    a[12], a[15] = -0.06, -0.02
    b[10:] = 0.0
    b[12], b[15] = -0.10, -0.04
    df = pd.DataFrame({"A": a, "B": b}, index=idx)
    r = cs.cluster_es_share(prices(df), {"A": 0.5, "B": 0.3}, {"B"}, alpha=0.20, min_tail=2, min_days=10)
    check("short history: window limited to the 10 common days, not 20",
          r["n_days"] == 10 and r["window_start"] == "2026-11-16" and r["window_end"] == "2026-11-27",
          f"{r['n_days']} {r['window_start']}..{r['window_end']}")
    check("short history: book ES and B's share use B's real returns",
          near(r["book_es_1d_pct"], -4.1, 1e-9) and near(r["es_share_pct"], 51.22, 1e-9),
          f"{r['book_es_1d_pct']} {r['es_share_pct']}")
    check("short history: tail days are the two common-window losses",
          r["tail_days"] == [{"date": "2026-11-18", "book_return_pct": -6.0},
                             {"date": "2026-11-23", "book_return_pct": -2.2}], str(r.get("tail_days")))
    check("short history: B reported as a gap with days covered and dates",
          r["short_history"] == [{"ticker": "B", "weight_pct_nav": 30.0, "days_covered": 10,
                                  "days_missing": 10, "first_date": "2026-11-16", "last_date": "2026-11-27"}]
          and any("B" in g and "10 of 20 days covered (2026-11-16 to 2026-11-27)" in g for g in r["gaps"])
          and any("window limited to the 10" in g for g in r["gaps"]), str(r.get("short_history")))
    s = cs.read_sentence(r)
    check("short history: read says window and tail days",
          "over 10 days (2026-11-16 to 2026-11-27; tail days 2026-11-18, 2026-11-23)" in s, s)

    # One missing price on a crash day: old zero-fill made the day a book tail day with B at 0%,
    # understating B. With the day excluded: 2026-11-06 R_p = 0.5*(-0.02) + 0.3*(-0.04) = -0.022,
    # ES = -2.2%, B contribution = 0.3*(-0.04) = -0.012 -> 0.012 / 0.022 = 54.55%.
    idx2 = pd.bdate_range("2026-11-02", periods=6)
    df2 = pd.DataFrame({"A": [0.01, -0.05, 0.01, 0.01, -0.02, 0.01],
                        "B": [0.0, np.nan, 0.0, 0.0, -0.04, 0.0]}, index=idx2)
    m = cs.cluster_es_share(prices(df2), {"A": 0.5, "B": 0.3}, {"B"}, alpha=0.20, min_tail=1, min_days=5)
    check("missing single day: dropped, not zero-filled",
          m["n_days"] == 5 and m["window_start"] == "2026-11-02" and m["window_end"] == "2026-11-09",
          f"{m['n_days']} {m['window_start']}..{m['window_end']}")
    check("missing single day: tail day and shares exclude it",
          near(m["book_es_1d_pct"], -2.2, 1e-9) and near(m["es_share_pct"], 54.55, 1e-9)
          and m["tail_days"] == [{"date": "2026-11-06", "book_return_pct": -2.2}],
          f"{m['book_es_1d_pct']} {m['es_share_pct']} {m.get('tail_days')}")
    check("missing single day: B gap names 5 of 6 days covered",
          m["short_history"] == [{"ticker": "B", "weight_pct_nav": 30.0, "days_covered": 5,
                                  "days_missing": 1, "first_date": "2026-11-02", "last_date": "2026-11-09"}],
          str(m.get("short_history")))

    # A column with no return at all is missing, never a flat line.
    allnan = cs.cluster_es_share(prices(pd.DataFrame({"A": np.full(6, 0.01), "Z": np.full(6, np.nan)}, index=idx2)),
                                 {"A": 0.5, "Z": 0.1}, {"A"}, alpha=0.20, min_tail=1, min_days=5)
    check("all-NaN column: Z listed missing, A computed", allnan["missing"] == [{"ticker": "Z", "weight_pct_nav": 10.0}]
          and allnan["n_days"] == 6 and allnan["short_history"] == [], str(allnan.get("missing")))


def test_closed_exchange():
    """Intent: a move over a day one exchange is shut counts once for every holding in the share of volatility.
    NYC and TYO are two lines in one company at one price, 40% of NAV each: 2026-11-06 +4%, 2026-11-11 -10%,
    2026-11-12 -5%, else flat. TYO is shut on 2026-11-11. The same company carries the same risk, so TYO is half
    of the book's: both move +4% and then 0.90 x 0.95 - 1 = -14.5%. On own returns without 2026-11-11 NYC has -5%
    there instead, and TYO's share is 70.22%.
    The tail share keeps own returns. Ten common days give one tail day at alpha 10%, 2026-11-12: NYC -5%, TYO
    -14.5%, so TYO is 14.5 / 19.5 = 74.36% of the loss."""
    nyc = np.zeros(11)
    nyc[4], nyc[7], nyc[8] = 0.04, -0.10, -0.05
    px = prices(pd.DataFrame({"NYC": nyc, "TYO": nyc}, index=pd.bdate_range("2026-11-02", periods=11)))
    px.loc["2026-11-11", "TYO"] = np.nan
    r = cs.cluster_es_share(px, {"NYC": 0.4, "TYO": 0.4}, {"TYO"}, alpha=0.10, min_tail=1, min_days=10)
    check("closed exchange: two lines in one company carry equal volatility", near(r["vol_share_pct"], 50.0, 1e-9),
          str(r["vol_share_pct"]))
    check("closed exchange: the worst day keeps each line's own loss", near(r["es_share_pct"], 74.36, 1e-9)
          and [d["date"] for d in r["tail_days"]] == ["2026-11-12"], f"{r['es_share_pct']} {r['tail_days']}")


def test_recipes():
    for rt in ("single-equity", "portfolio-action"):
        jobs = {j.label: j for j in pack_recipes.recipe(rt)}
        j = jobs.get("cluster_stress")
        check(f"recipe {rt}: cluster_stress is an optional book-level job writing cluster_stress.json",
              j is not None and j.optional and j.out == "cluster_stress.json" and "book" in j.needs
              and "{book}" in j.argv, str(j))


def test_run_cost():
    tmp = tempfile.mkdtemp()
    try:
        def cli(*argv):
            old = sys.argv
            sys.argv = ["run_cost.py", *argv]
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc.main()
            finally:
                sys.argv = old
            return json.loads(buf.getvalue())

        run = os.path.join(tmp, "2026-11-12-TEST")
        os.makedirs(os.path.join(run, "reports"))
        man = {"schema": 2, "run_id": "TEST", "status": "open", "roster": {"voting": ["a"]}}
        mp = os.path.join(run, "run_manifest.json")
        json.dump(man, open(mp, "w"), indent=2)
        for n in range(3):
            open(os.path.join(run, "reports", f"s{n}.md"), "w").write("x")

        out = cli(run, "--wall-min", "42.5", "--tokens", "1200000")
        c = out["cost"]
        check("cost: seats defaulted from reports/ and says so", c["seats"] == 3 and c["seats_source"] == "counted reports/", str(c))
        check("cost: given fields written, recorded_utc set", c["wall_time_min"] == 42.5 and c["tokens_total"] == 1200000
              and c["recorded_utc"].endswith("Z"))
        out = cli(run, "--seats", "9", "--models", "sonnet:7,opus:2", "--web-searches", "5", "--subagent-tokens", "800000")
        c = out["cost"]
        check("cost: --seats overrides; models parsed; earlier fields kept",
              c["seats"] == 9 and c["seats_source"] == "--seats" and c["models"] == {"sonnet": 7, "opus": 2}
              and c["web_searches"] == 5 and c["subagent_tokens"] == 800000 and c["tokens_total"] == 1200000)
        disk = json.load(open(mp))
        check("manifest: other content preserved", disk["run_id"] == "TEST" and disk["roster"] == {"voting": ["a"]}
              and disk["status"] == "open" and disk["cost"]["seats"] == 9)
        before = open(mp).read()
        shown = cli(run, "--show")
        check("--show prints the block and writes nothing", shown["cost"]["seats"] == 9 and open(mp).read() == before)
        check("parse_models: malformed entry raises", _raises(lambda: rc.parse_models("sonnet")))

        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "run_cost.py"), os.path.join(tmp, "nope")],
                           capture_output=True, text=True)
        check("no manifest: clear JSON error, exit 1", r.returncode == 1 and "run_manifest.json" in json.loads(r.stdout)["error"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


def test_systemic_universe_from_book():
    """systemic_tail pca --book must read portfolio_context.json `rows` (Yahoo symbols), not the
    file's top-level keys (2026-11-17 PORTFOLIO run: the universe came back as AS_OF, NAV, ...)."""
    import systemic_tail as st
    from common import IBKR_YAHOO
    check("IGLS maps to IGLS.L", IBKR_YAHOO.get("IGLS") == "IGLS.L", IBKR_YAHOO.get("IGLS"))
    d = tempfile.mkdtemp()
    try:
        p = os.path.join(d, "portfolio_context.json")
        with open(p, "w") as f:
            json.dump({"as_of": "2026-11-17", "nav": 100.0, "rows": [
                {"ticker": "RR.", "yahoo": "RR.L"}, {"ticker": "NVDA", "yahoo": "NVDA"}]}, f)
        uni, src, errs = st._load_universe(p, None, None)
        check("book rows -> yahoo universe", uni == ["RR.L", "NVDA"], str(uni))
        check("book source named", src == "book:portfolio_context.json", src)
        p2 = os.path.join(d, "norm.json")
        with open(p2, "w") as f:
            json.dump({"positions": [{"ticker": "AMZN"}]}, f)
        uni2, _, _ = st._load_universe(p2, None, None)
        check("positions wrapper still read", uni2 == ["AMZN"], str(uni2))
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    test_core()
    test_missing_prices()
    test_closed_exchange()
    test_recipes()
    test_run_cost()
    test_systemic_universe_from_book()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
