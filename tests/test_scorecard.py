"""Offline tests for tools/scorecard.py, the decision_review digest and the lessons register.

Scores are hand-computed; prices are synthetic and injected (no network).
Run: python tests/test_scorecard.py
"""
import datetime
import os
import shutil
import sys
import tempfile

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import decision_review as dr  # noqa: E402
import prior_context as pc  # noqa: E402
import scorecard as sc  # noqa: E402
from served_prices import quoted, served_by_yahoo  # noqa: E402

# The fixtures below price VWRP.L as the primary benchmark; the policy-derived value is kept to test it.
POLICY_PRIMARY = sc.PRIMARY
sc.PRIMARY = "VWRP.L"

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def near(a, b, tol=1e-6):
    return a is not None and abs(a - b) <= tol


def line(start, end, p0, p1):
    """Straight line of business-day closes from p0 on `start` to p1 on `end`."""
    idx = pd.bdate_range(start, end)
    n = len(idx) - 1
    return pd.Series([p0 + (p1 - p0) * i / n for i in range(len(idx))], index=idx, dtype=float)


def entry(dec_id, date, ticker, stance, review_by, v2=(), outcome="open", ref="100 USD"):
    return "\n".join([f"### {dec_id} — {date} — T ({'thesis'})", f"- Ticker(s): {ticker}",
                      f"- Ref-price: {ref}", f"- Stance: {stance}", f"- Review-by: {review_by}", *v2,
                      "- Decision:", "  - **Call:** x", "- Rationale:", "  - y", "- Context: z",
                      "- Agents/Tools: n/a", "- Kill / invalidation: t", f"- Outcome: {outcome}",
                      "- Link: theses/x/THESIS.md", ""])


def write(ddir, dec_id, text):
    os.makedirs(ddir, exist_ok=True)
    with open(os.path.join(ddir, dec_id + ".md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


# --------------------------------------------------------------------------- pure rules
def test_primary_benchmark_from_policy():
    """INV-2 item 9: the scorecard grades against config/policy.json's benchmark, not a hard-coded one."""
    import json
    with open(os.path.join(os.path.dirname(__file__), "..", "config", "policy.json"), encoding="utf-8") as fh:
        want = json.load(fh)["rules"]["benchmark"]["symbol"]
    assert POLICY_PRIMARY == want, (POLICY_PRIMARY, want)
    assert POLICY_PRIMARY in sc.BENCHMARKS


def test_rules():
    check("brier right at 0.7", near(sc.brier(0.7, 1), 0.09))
    check("brier wrong at 0.7", near(sc.brier(0.7, 0), 0.49))
    check("brier 50% is the no-skill 0.25", near(sc.brier(0.5, 1), sc.BRIER_NO_SKILL))
    ps = {"bull": 0.25, "base": 0.45, "bear": 0.30}
    # base realised: 0.25^2 + 0.55^2 + 0.30^2 = 0.0625 + 0.3025 + 0.09
    check("multiclass brier, base realised", near(sc.multiclass_brier(ps, "base"), 0.455))
    # bear realised: 0.25^2 + 0.45^2 + 0.70^2 = 0.0625 + 0.2025 + 0.49
    check("multiclass brier, bear realised", near(sc.multiclass_brier(ps, "bear"), 0.755))
    check("interval score inside = width", near(sc.interval_score(90, 110, 100), 20.0))
    check("interval score below = width + 4 * miss", near(sc.interval_score(90, 110, 80), 60.0))
    check("interval score above = width + 4 * miss", near(sc.interval_score(90, 110, 115), 40.0))
    scen = [{"name": "bull", "target": 175.0, "p": .25}, {"name": "base", "target": 100.0, "p": .45},
            {"name": "bear", "target": 50.0, "p": .30}]
    check("bucket: 110 is nearest base", sc.realised_bucket(110, scen) == "base")
    check("bucket: 140 is nearest bull (log distance)", sc.realised_bucket(140, scen) == "bull")
    check("bucket: 65 is nearest bear (log distance)", sc.realised_bucket(65, scen) == "bear")
    check("bootstrap CI needs 2 points", sc.bootstrap_ci([1.0]) is None)
    ci = sc.bootstrap_ci([0.0, 1.0] * 20)
    check("bootstrap CI brackets the mean and is seeded",
          ci[0] < 0.5 < ci[1] and ci == sc.bootstrap_ci([0.0, 1.0] * 20), str(ci))
    check("tickers: parentheticals dropped, IBKR symbols mapped, prose ignored",
          sc.entry_tickers("ORCL (peers MSFT, NOW)") == ["ORCL"] and sc.entry_tickers("NNND, HY9H") == ["0700.HK", "000660.KS"]
          and sc.entry_tickers("BAS.DE / VOW3.DE; basket of two") == ["BAS.DE", "VOW3.DE"] and sc.entry_tickers("BOOK") == ["BOOK"])
    rel = sc.reliability([(0.7, 1.0), (0.7, 0.0), (0.9, 1.0)])
    check("reliability bins", [(r["bin"], r["n"], r["hit_freq"]) for r in rel]
          == [("0.6-0.8", 2, 0.5), ("0.8-1.0", 1, 1.0)], str(rel))


# --------------------------------------------------------------------------- end to end
def make_prices(table):
    def get(tk):
        s = table.get(tk)
        if tk == "HLN.L" and s is not None:
            s = quoted(s, "GBp")
        return None if s is None else {"local": s, "gbp": s, "traded": lambda: s}
    return get


def test_scorecard():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n")
        S, E = "2026-01-02", "2026-12-31"
        H = "2026-07-01"   # 180 days after 2026-01-02
        px = {
            "UP": line(S, E, 100, 200),      # +~50% by the horizon
            "DOWN": line(S, E, 100, 50),
            "DIP": pd.concat([line(S, "2026-03-02", 100, 80), line("2026-03-03", E, 80, 140)]),
            "FLAT": line(S, E, 100, 100),
            "VWRP.L": line(S, E, 100, 120), "SPY": line(S, E, 100, 110), "IGLT.L": line(S, E, 100, 100),
        }
        good_v2 = ["- Horizon-days: 180", "- P-thesis: 0.7",
                   "- Scenarios: bull 175 (0.25) | base 100 (0.45) | bear 50 (0.30) USD",
                   "- Fair-value: 90 / 110 / 130 USD", "- Kill: UP weekly-close < 5 USD", "- Run-mode: committee",
                   "- Seats: fundamental=LONG:7, forensic-bear=AVOID:6"]
        write(ddir, "DEC-20260102-090000", entry("DEC-20260102-090000", "2026-01-02", "UP", "BUY 2%", H, good_v2))
        write(ddir, "DEC-20260102-090001", entry("DEC-20260102-090001", "2026-01-02", "DOWN", "BUY 2%", H,
                                                 ["- Horizon-days: 180", "- P-thesis: 0.7", "- Run-mode: none",
                                                  "- Kill: DOWN weekly-close < 5 USD"]))
        write(ddir, "DEC-20260102-090002", entry("DEC-20260102-090002", "2026-01-02", "DIP", "WAIT-FOR 0% now", H,
                                                 ["- Horizon-days: 180", "- P-thesis: 0.6",
                                                  "- Trigger: DIP close <= 85 USD -> BUY", "- Run-mode: none"]))
        write(ddir, "DEC-20260102-090003", entry("DEC-20260102-090003", "2026-01-02", "FLAT", "WAIT-FOR ≤$90 then 1%", H))
        write(ddir, "DEC-20260102-090004", entry("DEC-20260102-090004", "2026-01-02", "UP, DOWN", "BUY basket", H))
        write(ddir, "DEC-20260102-090005", entry("DEC-20260102-090005", "2026-01-02", "UP", "BUY 1%", "2027-06-30"))
        write(ddir, "DEC-20260102-090006", entry("DEC-20260102-090006", "2026-01-02", "BOOK", "HOLD", H, ref="NAV £100k"))
        write(ddir, "DEC-20260102-090007", entry("DEC-20260102-090007", "2026-01-02", "NOPE", "BUY 1%", H))

        rep = sc.build(log, "2026-12-31", prices=make_prices(px))
        rows = {r["id"][-1]: r for r in rep["entries"]}

        def at(s, day):
            s = s[s.index <= pd.Timestamp(day)]
            return float(s.iloc[-1])

        up_r = at(px["UP"], H) / 100 - 1
        vw_r = at(px["VWRP.L"], H) / 100 - 1
        spy_r = at(px["SPY"], H) / 100 - 1
        r = rows["0"]
        check("UP: resolved at Horizon-days", r["resolved"] and r["horizon_source"] == "Horizon-days"
              and r["horizon_end"] == "2026-07-01", str(r.get("horizon_end")))
        check("UP: GBP return", near(r["return_gbp_pct"], round(up_r * 100, 2), 0.011), str(r["return_gbp_pct"]))
        check("UP: excess vs primary", near(r["excess_pct"], round((up_r - vw_r) * 100, 2), 0.011))
        check("UP: three benchmarks reported", set(r["benchmarks"]) == {"VWRP.L", "SPY", "60/40"})
        check("UP: SPY excess", near(r["benchmarks"]["SPY"]["excess_pct"], round((up_r - spy_r) * 100, 2), 0.011))
        check("UP: 60/40 = 0.6 * VWRP + 0.4 * IGLT",
              near(r["benchmarks"]["60/40"]["return_gbp_pct"], round(0.6 * vw_r * 100, 2), 0.011))
        check("UP: brier (0.7 - 1)^2", r["right"] is True and near(r["brier"], 0.09))
        up_h = at(px["UP"], H)
        check("UP: scenario bucket + multiclass brier",
              r["scenario"]["realised"] == sc.realised_bucket(up_h, [{"name": "bull", "target": 175, "p": 0},
                                                                     {"name": "base", "target": 100, "p": 0},
                                                                     {"name": "bear", "target": 50, "p": 0}])
              and near(r["scenario"]["brier_multiclass"],
                       round(sc.multiclass_brier({"bull": .25, "base": .45, "bear": .30}, r["scenario"]["realised"]), 4)),
              str(r["scenario"]))
        want_is = sc.interval_score(90, 130, up_h) / 110
        check("UP: relative interval score on the fair-value band",
              near(r["fair_value"]["interval_score_rel"], round(want_is, 4), 1e-4)
              and r["fair_value"]["inside_band"] == (90 <= up_h <= 130), str(r["fair_value"]))

        r = rows["1"]
        check("DOWN: graded wrong, brier (0.7 - 0)^2", r["right"] is False and near(r["brier"], 0.49))

        r = rows["2"]
        wf = r["wait_for"]
        fill = wf["first_fill"]
        dip_h = at(px["DIP"], H)
        check("WAIT-FOR: trigger fills on the dip", wf["filled"] and "2026-02" in fill, str(wf))
        check("WAIT-FOR: buy-now return", near(wf["buy_now_return_gbp_pct"], round((dip_h / 100 - 1) * 100, 2), 0.011))
        want_wait = dip_h / at(px["DIP"], fill) - 1
        check("WAIT-FOR: wait-path return from the fill", near(wf["wait_return_gbp_pct"], round(want_wait * 100, 2), 0.011))
        check("WAIT-FOR: waiting gain = wait - buy-now, positive here",
              wf["waiting_gain_pct"] > 0 and near(wf["waiting_gain_pct"],
                                                  round((want_wait - (dip_h / 100 - 1)) * 100, 2), 0.02))
        check("WAIT-FOR: brier on P(fill): (0.6 - 1)^2", near(r["brier"], 0.16) and "filled" in r["brier_event"])
        check("WAIT-FOR is not graded directionally", r["right"] is None)

        r = rows["3"]
        wf = r["wait_for"]
        check("WAIT-FOR from prose: never fills on a flat line", wf["filled"] is False and wf["parsed_from_prose"] is True
              and wf["levels"] == ["FLAT close <= 90 USD"], str(wf))
        check("WAIT-FOR unfilled: wait path sat in cash", wf["wait_return_gbp_pct"] == 0.0
              and near(wf["waiting_gain_pct"], 0.0, 0.011))
        check("review-by is the horizon when Horizon-days is absent", r["horizon_source"] == "Review-by")

        r = rows["4"]
        dn_r = at(px["DOWN"], H) / 100 - 1
        check("basket: equal-weight mean of the legs", r["basket_n"] == 2
              and near(r["return_gbp_pct"], round((up_r + dn_r) / 2 * 100, 2), 0.011), str(r["return_gbp_pct"]))

        r = rows["5"]
        check("open entry is an interim mark, not resolved", r["status"] == "scored" and r["resolved"] is False
              and "brier" not in r)
        check("BOOK entry skipped with a reason", rows["6"]["status"] == "skipped" and "book" in rows["6"]["gap"])
        check("missing prices degrade to a gap", rows["7"]["status"] == "skipped" and "NOPE" in rows["7"]["gap"])

        ag = rep["aggregate"]
        check("aggregate counts", (ag["resolved"], ag["open_interim"], ag["skipped"]) == (5, 1, 2), str(ag)[:120])
        hr = ag["directional_vs_benchmark"]["VWRP.L"]["hit_rate"]
        # UP +50% and the basket (+50% and -25%, mean ~+12%) beat VWRP's ~+10%; DOWN does not.
        check("hit rate vs primary: UP right, DOWN wrong, basket right -> 2/3",
              hr["n"] == 3 and near(hr["mean"], 0.6667, 1e-4) and "n<10" in hr["note"], str(hr))
        check("hit-rate CI present", isinstance(hr["ci95"], list) and hr["ci95"][0] <= hr["mean"] <= hr["ci95"][1])
        check("directional brier mean of 0.09 and 0.49", ag["brier"]["n"] == 2 and near(ag["brier"]["mean"], 0.29))
        check("brier skill = 1 - 0.29/0.25", near(ag["brier"]["skill_vs_no_skill"], -0.16))
        check("wait-for aggregate", ag["wait_for"]["n"] == 2 and near(ag["wait_for"]["fill_rate"], 0.5)
              and ag["wait_for"]["parsed_from_prose"] == 1)
        check("passive-index regret reported for long-ish calls", ag["passive_index_regret"]["n"] == 3)
        seats = rep["by_seat"]
        check("per-seat record from committee runs only", set(seats) == {"fundamental", "forensic-bear"}
              and seats["fundamental"]["mean"] == 1.0 and seats["forensic-bear"]["mean"] == 0.0
              and "do not reweight" in seats["fundamental"]["note"], str(seats))
        check("primary benchmark + base currency stated", rep["primary_benchmark"] == "VWRP.L"
              and rep["base_currency"] == "GBP")

        since = sc.build(log, "2026-12-31", since="2026-06-01", prices=make_prices(px))
        check("--since filters entries", since["entries"] == [])
        png = sc.write_png(rep, os.path.join(tmp, "s.png"))
        check("png written", png is not None and os.path.getsize(png) > 2000)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- scorecard v2 fixes
def test_scorecard_fixes():
    import vocab
    check("vocab: pure digits and ISIN codes rejected, suffixed numerics kept",
          not vocab.is_plausible_ticker("2026") and not vocab.is_plausible_ticker("JE00B68GSP26")
          and all(vocab.is_plausible_ticker(t) for t in ("0700.HK", "3750.HK", "1211.HK", "NVDA", "^TNX", "BZ=F")))
    check("vocab: stop-list words rejected",
          not any(vocab.is_plausible_ticker(t) for t in ("ISIN", "CLUSTER", "AI-INFRA", "CASH", "PORTFOLIO", "FX")))
    check("vocab: FRESH_CAPITAL is BUY/ADD and LONGISH is unchanged",
          vocab.FRESH_CAPITAL == {"BUY", "ADD"} and "HOLD" in vocab.LONGISH)
    check("split_tickers: rejects reported, valid legs kept",
          sc.split_tickers("AI-INFRA CLUSTER — NVDA, ISIN JE00B68GSP26, 2026, 3750.HK")
          == (["NVDA", "3750.HK"], ["AI-INFRA", "CLUSTER", "ISIN", "JE00B68GSP26", "2026"]))

    tmp = tempfile.mkdtemp()
    try:
        log = os.path.join(tmp, "DECISION_LOG.md")
        S, E, H = "2026-01-02", "2026-12-31", "2026-07-01"
        px = {"UP": line(S, E, 100, 200), "DOWN": line(S, E, 100, 50), "FLAT": line(S, E, 100, 100),
              "HLN.L": line(S, E, 100, 150), "EFA": line(S, E, 100, 105),
              "VWRP.L": line(S, E, 100, 120), "SPY": line(S, E, 100, 110), "IGLT.L": line(S, E, 100, 100)}
        h = "- Horizon-days: 180"
        parts = [
            # entry benchmark: existing key, a fetched one, an unfetchable one, and the default
            entry("DEC-901", S, "UP", "BUY 2%", H, [h, "- Benchmark: SPY"]),
            entry("DEC-902", S, "UP", "BUY 2%", H, [h, "- Benchmark: EFA"]),
            entry("DEC-903", S, "UP", "BUY 2%", H, [h, "- Benchmark: NOBENCH"]),
            entry("DEC-904", S, "UP", "BUY 2%", H, [h]),
            # currency mismatch: USD scenarios / fair value on a pence-quoted .L line
            entry("DEC-905", S, "HLN.L", "BUY 2%", H,
                  [h, "- Scenarios: bull 175 (0.25) | base 100 (0.45) | bear 50 (0.30) USD", "- Fair-value: 90 / 110 / 130 USD"],
                  ref="100 GBX"),
            # non-ticker tokens
            entry("DEC-906", S, "ISIN, UP", "BUY 2%", H, [h]),
            entry("DEC-907", S, "2026", "BUY 2%", H, [h]),
            entry("DEC-908", S, "AI-INFRA CLUSTER — UP, DOWN", "BUY 2%", H, [h]),
            # HOLD vs fresh capital
            entry("DEC-909", S, "DOWN", "ADD 1%", H, [h]),
            entry("DEC-910", S, "UP", "HOLD", H, [h]),
            entry("DEC-911", S, "FLAT", "HOLD", H, [h]),
            # Ref-price: usable (97 vs close 100), stale (120), basket (not applied)
            entry("DEC-912", S, "UP", "BUY 2%", H, [h], ref="97 USD"),
            entry("DEC-913", S, "UP", "BUY 2%", H, [h], ref="120 USD"),
            entry("DEC-914", S, "UP, DOWN", "BUY 2%", H, [h], ref="97 USD"),
            # duplicated legacy id, different tickers; seats separate correctly only if keyed by tickers
            entry("DEC-954", S, "UP", "BUY 2%", H, [h, "- Run-mode: committee", "- Seats: fundamental=LONG:7"]),
            entry("DEC-954", S, "DOWN", "BUY 2%", H, [h, "- Run-mode: committee", "- Seats: fundamental=AVOID:7"]),
        ]
        with open(log, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# legacy\n\n" + "\n".join(parts))
        rep = sc.build(log, "2026-12-31", prices=make_prices(px))
        rows = {r["id"]: r for r in rep["entries"] if r["id"] != "DEC-954"}
        ag = rep["aggregate"]

        def at(s, day):
            s = s[s.index <= pd.Timestamp(day)]
            return float(s.iloc[-1])

        up_r = at(px["UP"], H) / 100 - 1
        dn_r = at(px["DOWN"], H) / 100 - 1
        efa_r = at(px["EFA"], H) / 100 - 1
        spy_r = at(px["SPY"], H) / 100 - 1
        vw_r = at(px["VWRP.L"], H) / 100 - 1

        # 1. entry benchmark
        r = rows["DEC-901"]
        check("entry benchmark: existing key reused", r["benchmark_entry"] == "SPY"
              and near(r["excess_entry_pct"], r["benchmarks"]["SPY"]["excess_pct"]) and r["right_entry"] is True)
        r = rows["DEC-902"]
        check("entry benchmark: fetched through the price function",
              r["benchmark_entry"] == "EFA" and near(r["excess_entry_pct"], round((up_r - efa_r) * 100, 2), 0.011),
              str(r.get("excess_entry_pct")))
        r = rows["DEC-903"]
        check("entry benchmark: failure is a gap, entry still scored", r["status"] == "scored"
              and "excess_entry_pct" not in r and any("NOBENCH" in g for g in r["gaps"]))
        r = rows["DEC-904"]
        check("entry benchmark defaults to the primary", r["benchmark_entry"] == "VWRP.L"
              and near(r["excess_entry_pct"], r["excess_pct"]))
        eb = ag["directional_vs_entry_benchmark"]
        check("aggregate vs entry benchmark: same shape, counts per benchmark",
              set(eb["hit_rate"]) >= {"n", "mean", "ci95"} and "mean_excess_pct" in eb
              and eb["by_benchmark"]["SPY"] == 1 and eb["by_benchmark"]["EFA"] == 1 and "NOBENCH" not in eb["by_benchmark"],
              str(eb["by_benchmark"]))
        check("three standard benchmark aggregates unchanged", set(ag["directional_vs_benchmark"]) == {"VWRP.L", "SPY", "60/40"})

        # 2. currency mismatch is recorded, not silent
        r = rows["DEC-905"]
        check("currency mismatch: gaps recorded, scores absent",
              "scenario" not in r and "fair_value" not in r
              and any(g.startswith("scenarios: currency USD does not match quote currency GBp") for g in r["gaps"])
              and any(g.startswith("fair_value: currency USD") for g in r["gaps"]), str(r["gaps"]))
        check("aggregate unscored_gaps counts both", ag["unscored_gaps"] == {"scenarios": 1, "fair_value": 1}, str(ag["unscored_gaps"]))

        # 3. non-ticker tokens
        r = rows["DEC-906"]
        check("non-ticker token dropped, valid leg scored",
              r["status"] == "scored" and r["gaps"] == ["non-ticker token: ISIN"] and r["basket_n"] is None
              and near(r["return_gbp_pct"], round(up_r * 100, 2), 0.011))
        r = rows["DEC-907"]
        check("only a non-ticker token: skipped with the reason", r["status"] == "skipped" and r["gap"] == "non-ticker token: 2026")
        r = rows["DEC-908"]
        check("basket keeps its valid legs", r["basket_n"] == 2 and "non-ticker token: AI-INFRA" in r["gaps"]
              and near(r["return_gbp_pct"], round((up_r + dn_r) / 2 * 100, 2), 0.011))

        # 4. passive-index regret split: BUY/ADD directional rows vs HOLD rows
        fresh_ids = ("DEC-901", "DEC-902", "DEC-903", "DEC-904", "DEC-905", "DEC-906", "DEC-908", "DEC-909",
                     "DEC-912", "DEC-913", "DEC-914")
        want_n = sum(1 for i in fresh_ids if rows[i].get("right") is not None) + 2   # + the two DEC-954 BUYs
        check("passive_index_regret is BUY/ADD only", ag["passive_index_regret"]["n"] == want_n
              and "BUY, ADD" in ag["passive_index_regret"]["meaning"], str(ag["passive_index_regret"]["n"]))
        hold = ag["passive_index_regret_hold"]
        want_hold = (rows["DEC-910"]["excess_pct"] + rows["DEC-911"]["excess_pct"]) / 2
        check("passive_index_regret_hold covers HOLD only", hold["n"] == 2 and near(hold["mean"], round(want_hold, 4), 1e-3)
              and "ci95" in hold and "meaning" in hold, str(hold))

        # 5. Ref-price start
        r = rows["DEC-912"]
        check("Ref-price in quote ccy within 5% is the start price", r["start_price_source"] == "ref_price"
              and near(r["return_gbp_pct"], round((at(px["UP"], H) / 97 - 1) * 100, 2), 0.011), str(r["return_gbp_pct"]))
        r = rows["DEC-913"]
        check("Ref-price >5% from the close: close kept, discrepancy noted", r["start_price_source"] == "entry_close"
              and near(r["return_gbp_pct"], round(up_r * 100, 2), 0.011)
              and any(g.startswith("ref_price: Ref-price 120") and "+20.0%" in g for g in r["gaps"]), str(r["gaps"]))
        r = rows["DEC-914"]
        check("Ref-price not applied to a basket", r["start_price_source"] == "entry_close"
              and near(r["return_gbp_pct"], round((up_r + dn_r) / 2 * 100, 2), 0.011))
        check("matching Ref-price leaves the existing numbers alone", rows["DEC-901"]["start_price_source"] == "ref_price"
              and near(rows["DEC-901"]["return_gbp_pct"], round(up_r * 100, 2), 0.011))
        check("benchmarks still start from the entry-date close",
              near(rows["DEC-912"]["benchmarks"]["SPY"]["return_gbp_pct"], round(spy_r * 100, 2), 0.011)
              and near(rows["DEC-912"]["benchmarks"]["VWRP.L"]["return_gbp_pct"], round(vw_r * 100, 2), 0.011))

        # 6. duplicated ids
        dups = [r for r in rep["entries"] if r["id"] == "DEC-954"]
        check("duplicate ids: both entries scored separately",
              len(dups) == 2 and {r["tickers"] for r in dups} == {"UP", "DOWN"} and all(r["status"] == "scored" for r in dups))
        # UP+LONG right and DOWN+AVOID right -> 1.0; an id-only join would hand one entry the other's row
        check("duplicate ids: per-seat join keyed by (id, tickers)",
              rep["by_seat"]["fundamental"]["n"] == 2 and rep["by_seat"]["fundamental"]["mean"] == 1.0,
              str(rep["by_seat"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- digest
def test_ctce_ljpy_prices():
    """The 2026-12-30 scorecard skipped every CTCE and LJPY call: Yahoo knows neither bare code, and its daily
    LJPY.L history starts 2026-12-02, after every LJPY call. The entry is invented in the log's form."""
    import common
    ljpy_line = "LJPY / LJPY.L; reference USD/JPY; ISIN XS0000000009"
    ctce_line = "0005.HK, 0066.HK, 600519.SS, 000333.SZ, CTCE"
    check("bare LJPY is the LSE line, priced once", sc.split_tickers(ljpy_line)[0] == ["LJPY.L"],
          str(sc.split_tickers(ljpy_line)))
    check("bare CTCE is the LSE line", sc.split_tickers(ctce_line)[0][-1] == "CTCE.L", str(sc.split_tickers(ctce_line)))

    # Yahoo closes read 2026-12-31 (FXY dividend-adjusted).
    closes = {
        "FXY": pd.Series([57.58, 57.66, 58.5, 58.76, 58.48, 56.98, 56.98, 56.97], index=pd.to_datetime(
            ["2026-07-30", "2026-07-31", "2026-08-03", "2026-09-17", "2026-09-18", "2026-12-01", "2026-12-02",
             "2026-12-03"])),
        "LJPY.L": pd.Series([22.635, 22.605, 22.66, 22.3825], index=pd.to_datetime(
            ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-29"])),
    }

    def fake_history(tk, period):
        if tk not in closes:
            raise ValueError(f"No price data for {tk}")
        frame = closes[tk].rename("Close").to_frame()
        return quoted(frame, "USD") if tk == "LJPY.L" else frame

    saved = sc.yf_history, sc.to_base_prices
    sc.yf_history, sc.to_base_prices = fake_history, (lambda s, tk, base, period="2y": s)
    tmp = tempfile.mkdtemp()
    try:
        errs = []
        px = sc.make_prices(datetime.date(2026, 8, 2), errs)("LJPY.L")
        check("LJPY.L retains its USD quote through the proxy join", common.quote_currency("LJPY.L", px["local"]) == "USD")
        check("LJPY.L backfilled before its first Yahoo bar",
              px.get("proxy") == {"symbol": "FXY", "before": "2026-12-02"}, str(px.get("proxy")))
        check("FXY chained back from 22.635: 57.66 x 22.635 / 56.98 = 22.905 on 2026-07-31",
              near(px["local"].get(pd.Timestamp("2026-07-31")), 22.905, 1e-3), str(px["local"].get(pd.Timestamp("2026-07-31"))))
        check("LJPY.L's own bars kept from the join", px["local"]["2026-12-02":].tolist() == [22.635, 22.605, 22.66, 22.3825])

        ddir = os.path.join(tmp, "decisions")
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n")
        # The Ref-price is a print some days old, within 5% of the proxy close.
        write(ddir, "DEC-20260803-090000", entry(
            "DEC-20260803-090000", "2026-08-03", "LJPY.L (tracks JPY=X; hedge leg FXY)",
            "WAIT-FOR (rate decision) + PASS-on-buying-LJPY-today", "2026-09-17 (rate meetings, mid-Sep)",
            ref="LJPY ~USD 22.9 (last print 28-Jul; NAV ~23.0) · USD/JPY **157.55** (2026-08-03)"))
        rep = sc.build(log, "2026-12-31", prices=sc.make_prices(datetime.date(2026, 8, 3), errs))
        row = rep["entries"][0]
        check("LJPY call scored on FXY: 58.76 / 58.5 - 1 = +0.44% from 2026-08-03 to 2026-09-17, not +1.93% from 22.9",
              row.get("return_gbp_pct") == 0.44 and row.get("score_window") == ["2026-08-03", "2026-09-17"], str(row))
        check("row says FXY priced it", row.get("price_proxy") == ["LJPY.L: FXY returns before 2026-12-02"],
              str(row.get("price_proxy")))
        check("Ref-price not used on a proxy close, and the row says why", row.get("start_price_source") == "entry_close"
              and any("comes from the FXY proxy" in g for g in row["gaps"]), str(row["gaps"]))
    finally:
        sc.yf_history, sc.to_base_prices = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_comparison_parts():
    """The scorecard scored every name on a Ticker(s) line as a basket leg, the comparators and reference FX pairs
    after its ';' included; a line can name its peers there the same way. Both lines are invented in the log's form."""
    basket = "7203.T, 9432.T, 2914.T, 4502.T; comparators EWJ, DXJ, IJPN.L; FX JPY=X, GBPJPY=X"
    check("comparators and FX pairs are not legs", sc.split_tickers(basket) == (["7203.T", "9432.T", "2914.T", "4502.T"], []),
          str(sc.split_tickers(basket)))
    single = "7203.T (ADR TM / TOYOF); peers F GM HMC STLA 7267.T"
    check("peers after ';' are not legs", sc.split_tickers(single) == (["7203.T"], []), str(sc.split_tickers(single)))


def test_screen_parts():
    """A scan's call is graded only on the names it is on (the owner's choice): the first two lines name them, then
    list the screen; the third is a PASS on the basket it screened. All three are invented in the log's form."""
    named = ("KO, PEP (full reviews); scan universe KHC, GIS, CAG, HSY, MKC, CLX, MDLZ, SJM (+XLP benchmark; UL named "
             "in passing) — see `theses/2099-07-21-FOOD-SCAN/universe.json`; Mars and Ferrero are private (no line to "
             "buy); **Kellanova (K) and Hershey (HSY) both checked as still listed**")
    check("the scan universe is not graded", sc.split_tickers(named)[0] == ["KO", "PEP"], str(sc.split_tickers(named)))
    twice = ("7203.T, 7267.T, GM, STLA, F; broader screen HMC, VOW3.DE, F, BMW.DE, RNO.PA, 005380.KS, 7201.T, 1211.HK; "
             "comparators XLY, CARZ")
    check("the broader screen is not graded; F, named in both, is",
          sc.split_tickers(twice)[0] == ["7203.T", "7267.T", "GM", "STLA", "F"], str(sc.split_tickers(twice)))
    whole = ("screen = KO PEP MNST KDP 2503.T 2802.T GIS CAG AXFO.ST ESSITY-B.ST 000858.SZ 600519.SS 097950.KS; "
             "actionable = NESN.SW (Nestle), BN.PA (Danone), GIS; comparators XLP SPY VGK")
    basket = "KO PEP MNST KDP 2503.T 2802.T GIS CAG AXFO.ST ESSITY-B.ST 000858.SZ 600519.SS 097950.KS NESN.SW BN.PA".split()
    check("a screen that opens the line is the basket graded", sc.split_tickers(whole)[0] == basket,
          str(sc.split_tickers(whole)))


# Two invented yen calls written the way the legacy log writes them: header, Ticker(s), Ref-price, Stance, Review-by.
YEN_WAIT = ("DEC-925", "2026-07-20", "USD/JPY (JPY=X): WAIT-FOR <161.0 close to add to long-yen; a small option first "
            "(≤0.5% NAV); out >164.5 (thesis)", "JPY=X",
            "USD/JPY 162.50 (20-Jul-2026); rate gap ~1.90pp; net futures −88.4k (z −0.80)",
            "WAIT-FOR (<161.0 daily close to add to long-yen) + STARTER (a small option ≤0.5% NAV now) + NO-SPOT-YET",
            "2026-07-30")
YEN_BASKET = ("DEC-954", "2026-08-04", "LJPY (WisdomTree Long JPY Short USD): WAIT — the <161.0 level printed once and "
              "is unconfirmed; nothing new (thesis)",
              "LJPY.L, JPY=X", "USD/JPY 157.60 (close, 2026-08-04); LJPY.L £22.950 (2026-08-04)",
              "WAIT (nothing new in LJPY/long-yen now; a small position once confirmed)", "2026-09-22")


def legacy(dec_id, date, title, tickers, ref, stance, review_by):
    return entry(dec_id, date, tickers, stance, review_by, ref=ref).replace("— T (thesis)", f"— {title}", 1)


def test_fx_pair_calls():
    """INV-32: the scorecard priced JPY=X (USD/JPY, yen per dollar) as a dollar price, so a long-yen call on it
    scored long USD/JPY times GBP per dollar. INV-44: read through the shared fetch, the scorecard, the hit rate
    and the watcher date USD/JPY's close below 161 on the 2026-07-30 session, inside the call's Review-by.
    Closes are Yahoo's, read 2026-12-31: every JPY=X session from 07-14 to 08-05."""
    import common
    import decision_scoring as ds
    check("JPY=X is USD/JPY, quoted in yen", common.fx_pair("JPY=X") == ("USD", "JPY")
          and common.quote_currency("JPY=X") == "JPY", str(common.fx_pair("JPY=X")))
    check("a pair quoted in sterling is in pounds, not pence", ds.ccy_matches("GBP", "EURGBP=X")
          and not ds.ccy_matches("GBp", "EURGBP=X"))

    closes = {
        "JPY=X": pd.Series([162.429, 162.187, 162.072, 162.376, 162.512, 162.487, 163.186, 163.081, 163.832, 163.611,
                            163.771, 163.864, 163.3, 160.183, 157.582, 157.529, 157.692, 157.369, 157.464],
                           index=pd.to_datetime(
            ["2026-07-14", "2026-07-15", "2026-07-16", "2026-07-17", "2026-07-20", "2026-07-21", "2026-07-22",
             "2026-07-23", "2026-07-24", "2026-07-27", "2026-07-28", "2026-07-29", "2026-07-30", "2026-07-31",
             "2026-08-03", "2026-08-04", "2026-08-05", "2026-09-22", "2026-09-23"])),
        "FXY": pd.Series([57.66, 58.5, 58.15, 58.21, 57.88, 56.98, 56.98, 56.97], index=pd.to_datetime(
            ["2026-07-31", "2026-08-03", "2026-08-04", "2026-09-22", "2026-09-23", "2026-12-01", "2026-12-02",
             "2026-12-03"])),
        "LJPY.L": pd.Series([22.635, 22.605], index=pd.to_datetime(["2026-12-02", "2026-12-03"])),
        "USDGBP=X": pd.Series([0.74289, 0.7412, 0.74477, 0.74344, 0.74789, 0.74945, 0.76833, 0.76821],
                              index=pd.to_datetime(["2026-07-31", "2026-08-03", "2026-08-04", "2026-08-05",
                                                    "2026-09-22", "2026-09-23", "2026-12-02", "2026-12-03"])),
    }

    tmp = tempfile.mkdtemp()
    try:
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n\n" + legacy(*YEN_BASKET) + "\n" + legacy(*YEN_WAIT))
        with served_by_yahoo(closes, units={"LJPY.L": "USD", "VWRP.L": "GBP"}):
            rep = sc.build(log, "2026-12-31", prices=sc.make_prices(datetime.date(2026, 7, 14), []))
            wait = ds.parse_log(log)[1]
            ds.score_entry(wait, [], asof="2026-07-30")
            watch = dr.evaluate_entry(ds.parse_log(log)[1], "2026-12-31")
        r_basket, r_wait = rep["entries"]
        long_yen = "long JPY / short USD, the inverse of JPY=X (the side the title or Stance line names)"
        check("basket: JPY=X held long yen", r_basket.get("fx_legs") == {"JPY=X": long_yen}, str(r_basket.get("fx_legs")))
        # JPY=X leg, unconverted, each close on the session it ends (Yahoo's next row): 157.692 / 157.464 - 1 =
        # +0.145%. LJPY.L leg, FXY in GBP: 58.21 / 58.15 x 0.74945 / 0.74344 - 1 = +0.912%. Basket +0.53%.
        check("basket: both legs long yen, +0.53% from 2026-08-04 to 2026-09-22", r_basket.get("return_gbp_pct") == 0.53
              and r_basket.get("score_window") == ["2026-08-04", "2026-09-22"], str(r_basket))
        # Buying yen at the 162.50 Ref-price instead of waiting: 162.50 / 160.183 - 1 = +1.45%; waiting lost that.
        wf = r_wait.get("wait_for") or {}
        check("wait: buy-now is long yen from the Ref-price, +1.45%", r_wait.get("return_gbp_pct") == 1.45
              and r_wait.get("start_price_source") == "ref_price" and wf.get("buy_now_return_gbp_pct") == 1.45
              and wf.get("waiting_gain_pct") == -1.45, str(r_wait))
        check("wait: the yen-per-dollar trigger filled on the 2026-07-30 session, by its Review-by",
              wf.get("levels") == ["JPY=X close < 161 JPY"] and wf.get("filled") is True
              and wf.get("first_fill") == "2026-07-30", str(wf))
        levels = [{k: x.get(k) for k in ("line", "fired", "first_date", "close")} for x in watch["levels"]]
        check("watcher: the same level reached on 2026-07-30 at 160.183", levels == [
            {"line": "JPY=X close < 161 JPY", "fired": True, "first_date": "2026-07-30", "close": 160.183}], str(levels))
        check("hit rate: the wait moved +1.45% the call's way", wait.get("pct_move_since_ref") == 1.45
              and wait.get("fx_side") == long_yen, str({k: wait.get(k) for k in ("scoring", "gap", "pct_move_since_ref")}))

        quoted = {"title": "GBP/USD thesis", "stance_raw": "BUY 2% (offsets the book's dollar exposure)"}
        check("a pair with no side named is held as Yahoo quotes it", ds.fx_side(quoted, "GBPUSD=X") == {
            "long": "GBP", "short": "USD", "inverted": False, "basis": "unstated"}, str(ds.fx_side(quoted, "GBPUSD=X")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


THREE_LEGS = ("DEC-932", "2026-07-21", "Packaged-food SCAN (12 names) + 3 closer looks: KO BUY-STAGED (6/10) · PEP "
              "WATCH-FOR/PASS at $148 (5/10) · HSY WATCH-FOR/PASS at $176 (4/10) (thesis)",
              "PEP, KO, HSY (scan universe = 12 food names, see theses/2099-07-21-FOOD-SCAN/universe.json)",
              "KO $81.10 · PEP $148.20 · HSY $176.40 (2026-07-20 close)",
              "KO BUY-STAGED (a small first part now, more at $70–74) · PEP WATCH-FOR (PASS at this price; buy sub-$130 "
              "or once volumes grow) · HSY WATCH-FOR (PASS at this price; buy sub-$150 or once cocoa costs fall)",
              "2026-10-20 (next print cycle — the KO/PEP/HSY volume figures decide)")
HOLD_CORE = ("DEC-908", "2026-09-01", "GIS yearly check after its spring figures (thesis)", "GIS",
             "$40.60 (2026-08-31 close; +1.20% on the day)",
             "HOLD-CORE / HOLD-30-conditional / no adds. Not a short.",
             "2026-11-19 (Q1 FY27 print) or any kill trigger")


def test_legacy_stance_spellings():
    """The review of the legacy closes found calls closed as expired with no verdict because the scorer did not read
    their stance spelling; the owner chose to re-grade them. Each spelling is one the log uses, in an invented line;
    closes are Yahoo's, read 2026-12-31."""
    import decision_scoring as ds
    lines = {   # Stance line: the token it is graded as
        "BUY-STAGED (first ~2% NAV; ≤5% before results / ≤9% ever; WAIT-FOR a clean quarter to add)": "BUY",
        "BUY-CONDITIONAL (paid for by a sale; nothing sent)": "BUY",
        "**STAGED BUY** (nothing sent)": "BUY",
        "**STAGGER** — in three parts, conviction **5/10**, 3–9 months": "BUY",
        HOLD_CORE[5]: "HOLD",
        "TRIM-TO-CAP / DE-RISK — finish the second cut to the sector cap now": "TRIM",
        "NEITHER / PASS on the pair · rank KO > PEP · watch only": "PASS",
        "WAIT (nothing at this price; not a short)": "WAIT-FOR",
        "DEPLOY-AND-PRUNE (cash 30% → 20%)": "DEPLOY-AND-PRUNE",   # not taught: stays as written
    }
    for stance, want in lines.items():
        check(f"{stance[:24]!r} read as {want}", ds.graded_stance(stance) == want, str(ds.graded_stance(stance)))
    legs = ds.leg_stances(THREE_LEGS[5], ["PEP", "KO", "HSY"])
    check("each leg read from its own segment", legs == {"KO": "BUY", "PEP": "WATCH-FOR", "HSY": "WATCH-FOR"}, str(legs))
    check("a line led by a stance word has no legs", ds.leg_stances(
        "BUY-STAGED (build up in HG=F/COPA, once confirmed) + HOLD (KO/PEP part, fixed stop)",
        ["HG=F", "COPA", "KO", "PEP"]) == {})

    closes = {
        "KO": pd.Series([81.03364, 92.97353], index=pd.to_datetime(["2026-07-21", "2026-10-20"])),
        "GIS": pd.Series([40.32349, 34.48], index=pd.to_datetime(["2026-09-01", "2026-11-19"])),
        "VWRP.L": pd.Series([140.86, 142.74001, 143.06, 138.02], index=pd.to_datetime(
            ["2026-07-21", "2026-09-01", "2026-10-20", "2026-11-19"])),
        "USDGBP=X": pd.Series([0.74451, 0.74743, 0.738, 0.7399, 0.7514, 0.74776, 0.76065, 0.76415],
                              index=pd.to_datetime(["2026-07-21", "2026-07-22", "2026-09-01", "2026-09-02",
                                                    "2026-10-20", "2026-10-21", "2026-11-19", "2026-11-20"])),
    }

    tmp = tempfile.mkdtemp()
    try:
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n\n" + legacy(*HOLD_CORE) + "\n" + legacy(*THREE_LEGS))
        with served_by_yahoo(closes, units={"LJPY.L": "USD", "VWRP.L": "GBP"}):
            rep = sc.build(log, "2026-12-31", prices=sc.make_prices(datetime.date(2026, 7, 21), []))
            hold = ds.parse_log(log)[0]
            ds.score_entry(hold, [], asof="2026-11-19")
        r_hold, r_legs = rep["entries"]
        # KO in GBP with the next session's USDGBP: 92.97353 x 0.74776 / (81.03364 x 0.74743) - 1 = +14.79%,
        # against VWRP.L 143.06 / 140.86 - 1 = +1.56%. PEP and HSY were never priced.
        check("three legs: only the KO leg graded, as a BUY, right", r_legs.get("stance") == "BUY"
              and r_legs.get("cluster") == "KO" and r_legs.get("return_gbp_pct") == 14.79 and r_legs.get("right") is True
              and r_legs.get("legs_not_graded") == ["PEP WATCH-FOR", "HSY WATCH-FOR"], str(r_legs))
        # The three legs together read "mixed". KO has no taxonomy cluster, so its theme is its own ticker.
        check("three legs: theme taken from the graded KO leg", r_legs.get("theme") == "KO", str(r_legs.get("theme")))
        # From the Ref-price: 34.48 x 0.76415 / (40.60 x 0.7399) - 1 = -12.29%; VWRP.L 138.02 / 142.74001 - 1 = -3.31%.
        check("HOLD-CORE graded as a HOLD, wrong", r_hold.get("stance") == "HOLD"
              and r_hold.get("stance_written") == "HOLD-CORE" and r_hold.get("return_gbp_pct") == -12.29
              and r_hold.get("right") is False, str(r_hold))
        # Hit rate, local currency from the Ref-price: 34.48 / 40.60 - 1 = -15.07%.
        check("hit rate: HOLD-CORE graded as a HOLD, wrong", hold.get("stance") == "HOLD"
              and hold.get("call") == "wrong" and hold.get("pct_move_since_ref") == -15.07, str(hold.get("call")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_phpt_aiga_prices():
    """The review of the legacy closes found two calls short of a leg: Yahoo has daily PHPT.L bars only from
    2026-12-30 and AIGA.L bars from 2026-11-30, after both calls. Both are USD lines, and PPTX.L and AGAP.L are
    the same products' pence lines. Closes are Yahoo's, read 2026-12-31."""
    import common
    fx_days = pd.to_datetime(["2026-08-26", "2026-08-27", "2026-08-28", "2026-09-16", "2026-09-17",
                              "2026-10-15", "2026-10-16", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-29",
                              "2026-12-30", "2026-12-31"])
    closes = {
        "AGAP.L": pd.Series([511.75, 527.5, 494.20001, 491.14999], index=pd.to_datetime(
            ["2026-08-26", "2026-09-16", "2026-11-27", "2026-11-30"])),
        "AIGA.L": pd.Series([6.39875, 6.4375], index=pd.to_datetime(["2026-11-30", "2026-12-02"])),
        "PPTX.L": pd.Series([12291.5, 11107.5, 9938.0, 9851.0], index=pd.to_datetime(
            ["2026-08-27", "2026-10-15", "2026-12-29", "2026-12-30"])),
        "PHPT.L": pd.Series([125.21], index=pd.to_datetime(["2026-12-30"])),
        "GBPUSD=X": pd.Series([1.3647, 1.35969, 1.35971, 1.34735, 1.33829, 1.32301, 1.32732, 1.31074,
                               1.30965, 1.30412, 1.27779, 1.27324, 1.27175], index=fx_days),
        "USDGBP=X": pd.Series([0.73276, 0.73546, 0.73545, 0.7422, 0.74722, 0.75585, 0.7534, 0.76293,
                               0.76356, 0.7668, 0.7826, 0.7854, 0.78867], index=fx_days),
    }

    with served_by_yahoo(closes, units={"AIGA.L": "USD", "PHPT.L": "USD", "AGAP.L": "GBp", "PPTX.L": "GBp"}):
        errs = []
        prices = sc.make_prices(datetime.date(2026, 8, 26), errs)
        aiga, phpt = prices("AIGA.L"), prices("PHPT.L")
        check("AIGA.L and PHPT.L keep USD through their pence-quoted proxies",
              common.quote_currency("AIGA.L", aiga["local"]) == "USD"
              and common.quote_currency("PHPT.L", phpt["local"]) == "USD")
        check("AIGA.L and PHPT.L backfilled before their first Yahoo bar", aiga.get("proxy") == {
            "symbol": "AGAP.L", "before": "2026-11-30"} and phpt.get("proxy") == {"symbol": "PPTX.L", "before": "2026-12-30"},
            str((aiga.get("proxy"), phpt.get("proxy"), errs)))
        # AGAP.L in USD at the next session's GBPUSD, scaled to meet AIGA.L's first close:
        # 527.5 x 1.33829 x 6.39875 / (491.14999 x 1.30412) = 7.052387 on 2026-09-16.
        check("AGAP.L chained back into AIGA.L in dollars", near(aiga["local"].get(pd.Timestamp("2026-09-16")), 7.052387),
              str(aiga["local"].get(pd.Timestamp("2026-09-16"))))
        # 11107.5 x 1.32732 x 125.21 / (9851.0 x 1.27175) = 147.349583 on 2026-10-15.
        check("PPTX.L chained back into PHPT.L in dollars", near(phpt["local"].get(pd.Timestamp("2026-10-15")), 147.349583),
              str(phpt["local"].get(pd.Timestamp("2026-10-15"))))
        # A window in GBP: (527.5 x 1.33829 x 0.74722) / (511.75 x 1.35969 x 0.73546) - 1 = +3.077618%.
        win = sc._window(aiga["gbp"], datetime.date(2026, 8, 26), datetime.date(2026, 9, 16))
        check("AIGA.L has a GBP window before its first bar", win is not None and near(win[0], 0.03077618), str(win))


def test_digest():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        asof = "2026-06-30"
        S = "2026-01-02"
        px = {"FIRE": line(S, asof, 100, 80), "NEAR": line(S, asof, 100, 92), "STOP": line(S, asof, 100, 60),
              "CALM": line(S, asof, 100, 100), "PROSE": line(S, asof, 100, 88)}
        mk = lambda n, tk, stance, rb, v2=(), outcome="open": write(
            ddir, f"DEC-20260102-10000{n}", entry(f"DEC-20260102-10000{n}", "2026-01-02", tk, stance, rb, v2, outcome))
        mk(0, "FIRE", "WAIT-FOR", "2026-12-31", ["- Trigger: FIRE close <= 85 USD -> BUY"])
        mk(1, "NEAR", "WAIT-FOR", "2026-12-31", ["- Trigger: NEAR close <= 90 USD -> BUY"])
        mk(2, "STOP", "HOLD 3%", "2026-12-31", ["- Kill: STOP weekly-close < 70 USD"])
        mk(3, "CALM", "HOLD 2%", "2026-03-01", ["- Kill: CALM weekly-close < 50 USD",
                                                 "- Trigger: event: Q1 print 2026-05-10, orders >= 4bn USD",
                                                 "- Trigger: event: Q2 print 2026-07-04, margin > 10%"])
        mk(4, "PROSE", "WAIT-FOR ≤$90, then 1% (≤2% NAV max)", "2026-07-03")
        mk(5, "FIRE", "WAIT-FOR", "2026-01-31", ["- Trigger: FIRE close <= 85 USD -> BUY"], outcome="triggered — filled")

        calls = []

        def closes_fn(tk, start):
            calls.append(tk)
            if tk not in px:
                raise RuntimeError("network down")
            return px[tk]

        d = dr.digest(ddir, asof, closes_fn=closes_fn,
                      events_fn=lambda tk, today: {"days_to_earnings": 3 if tk == "CALM" else 40,
                                                   "next_earnings": "2026-07-03"})
        ids = lambda k: sorted(r["id"][-1] for r in d[k])
        check("digest: fired (machine Trigger lines only)", ids("fired") == ["0"], str(ids("fired")))
        check("digest: a level read from prose is listed apart and flagged",
              ids("fired_prose") == ["4"] and d["fired_prose"][0]["parsed_from_prose"] is True)
        check("digest: '≤2% NAV' is not read as a price",
              all("2 USD" not in r["line"] for r in d["fired"] + d["fired_prose"] + d["near"]))
        check("digest: near (92 vs 90 = +2.2%)", ids("near") == ["1"] and 2.0 < d["near"][0]["distance_pct"] < 2.5)
        check("digest: stop hit on a weekly close", ids("stop_hit") == ["2"])
        check("digest: lapsed, with days overdue", ids("lapsed") == ["3"] and d["lapsed"][0]["overdue_days"] == 121)
        check("digest: due within 7 days", ids("due_soon") == ["4"] and d["due_soon"][0]["days_left"] == 3)
        check("digest: dated event passed -> gate check due", [(r["id"][-1], r["date"]) for r in d["gate_checks_due"]]
              == [("3", "2026-05-10")])
        check("digest: dated event inside 7 days -> upcoming", [r["date"] for r in d["gate_checks_upcoming"]] == ["2026-07-04"])
        check("digest: earnings within 7 days", d["earnings_7d"] == [{"ticker": "CALM", "next_earnings": "2026-07-03", "days": 3}])
        check("digest: closed entries are ignored", d["open_entries"] == 5)
        check("digest: one price fetch per ticker", sorted(calls) == sorted(set(calls)))
        check("digest: counts match lists", all(d["counts"][k] == len(d[k]) for k in d["counts"]))
        md = dr.render_digest_md(d)
        check("digest markdown has every non-empty section",
              all(h in md for h in ("## Fired triggers (1)", "## Possible fills (level read from prose) (1)", "## Stops hit (1)", "## Near a level", "## Gate checks due (1)",
                                    "## Lapsed (open past Review-by) (1)", "Read-only")))

        mk(6, "GONE", "WAIT-FOR", "2026-12-31", ["- Trigger: GONE close <= 85 USD -> BUY"])
        d2 = dr.digest(ddir, asof, closes_fn=closes_fn)
        check("digest: a failed fetch is a gap, not a crash", any("GONE" in g for g in d2["gaps"]) and d2["counts"]["fired"] == 1)

        # legacy log entries are swept too
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(entry("DEC-901", "2026-01-05", "CALM", "HOLD", "2026-02-01"))
        d3 = dr.digest(ddir, asof, log=log, closes_fn=closes_fn)
        check("digest: legacy entries included", "DEC-901" in [r["id"] for r in d3["lapsed"]])
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(entry("DEC-902", "2026-01-05", "CALM", "HOLD", "2026-02-10 (Q4 print)", outcome="**open** — pending"))
            fh.write(entry("DEC-903", "2026-01-05", "CALM", "HOLD", "2026-02-10", outcome="**closed** 2026-03-01"))
            fh.write(entry("DEC-904", "2026-01-05", "CALM", "HOLD", "when the print lands"))
        d4 = dr.digest(ddir, asof, log=log, closes_fn=closes_fn)
        lap = [r["id"] for r in d4["lapsed"]]
        check("digest: annotated Review-by and bold **open are read", "DEC-902" in lap, str(lap))
        check("digest: bold **closed is closed; undated Review-by is not lapsed",
              "DEC-903" not in lap and "DEC-904" not in lap)
        check("review_date reads the first valid date", dr.review_date({"review_by": "first pull, or 2026-09-10, sooner"})
              == datetime.date(2026, 9, 10) and dr.review_date({"review_by": "2026-13-45 then 2026-10-01"}) == datetime.date(2026, 10, 1)
              and dr.review_date({"review_by": "tbd"}) is None)
        sheet = dr.render_lapsed_md(d4, {"entries": [
            {"id": "DEC-901", "status": "scored", "return_gbp_pct": 4.0, "excess_pct": -3.0, "right": False},
            {"id": "DEC-902", "status": "scored", "return_gbp_pct": 9.0, "excess_pct": 2.5, "right": True}]})
        check("lapsed worksheet proposes close-right / close-wrong from the scorecard",
              "| DEC-901 |" in sheet and "close-wrong" in sheet and "close-right" in sheet and "-3.0" in sheet)
        check("lapsed worksheet says it changed nothing", "no decision record has been edited" in sheet)
        check("lapsed worksheet without a scorecard falls back to review", "review" in dr.render_lapsed_md(d4))
        before = {f: open(os.path.join(ddir, f), "rb").read() for f in os.listdir(ddir)}
        dr.digest(ddir, asof, log=log, closes_fn=closes_fn)
        check("digest is read-only", before == {f: open(os.path.join(ddir, f), "rb").read() for f in os.listdir(ddir)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- lessons
def test_stance_level_reading():
    """INV-76: the Stance shapes the scorecard's old reader was tested on, read by the shared reader it now uses."""
    def read(stance, tk="GIS", at_entry=49.0):
        day = datetime.date(2026, 11, 2)
        found, unread = dr.stance_levels({"stance_raw": stance}, [tk])
        placed = dr.place_levels(found, lambda _: pd.Series([at_entry], index=pd.to_datetime([day])), day)
        return [(r["op"], r["level"], r["ccy"]) for r in placed], unread

    check("stance: buy level kept, stop level dropped",
          read("WAIT-FOR the 5 Nov print: <=0.8% NAV at <=$47 (0.4% first); stop-review close <$38")
          == ([("<=", 47.0, "USD")], []))
    check("stance: '>=' conditions are not entry levels",
          read("WAIT-FOR <=$33.50 after Q3; +0.4% <=$31 gated on net cash >=$34/sh", "KHC", 36.0)
          == ([("<=", 33.5, "USD"), ("<=", 31.0, "USD")], []))
    check("stance: sizes in bn / m / % are not prices",
          read("WAIT-FOR <=$112 with group sales <$90bn and debt <$150m, <=1.5% NAV", "CLX", 121.0)
          == ([("<=", 112.0, "USD")], []))
    check("stance: pence on a .L line", read("WAIT-FOR ≤360p", "TSCO.L", 385.0) == ([("<=", 360.0, "GBp")], []))
    check("stance: bare number takes the quote currency",
          read("WAIT-FOR <=124", "XMPL.DE", 131.6) == ([("<=", 124.0, "EUR")], []))
    levels, unread = read("WAIT-FOR <=$124", "XMPL.DE", 131.6)
    check("stance: a wrong-currency symbol is unread", levels == [] and len(unread) == 1, str(unread))
    check("stance: a level far from the price at entry is dropped", read("WAIT-FOR <=$5") == ([], []))
    check("stance: Istanbul lines are TRY",
          read("WAIT-FOR limit fills <=29.80", "EREGL.IS", 31.2) == ([("<=", 29.8, "TRY")], []))
    # An unsigned band takes the quote currency, so the yen sign must be read as JPY or it is silently USD.
    check("stance: yen sign on a band and a level",
          read("WAIT-FOR ¥21,000–24,000", "6857.T", 29300.0) == ([("<=", 24000.0, "JPY")], [])
          and read("WAIT-FOR ≤¥2,450", "7203.T", 2910.0) == ([("<=", 2450.0, "JPY")], []))
    lv, un = dr.stance_levels({"stance_raw": "WAIT-FOR ¥21,000–24,000"}, ["ATEYY"])
    check("stance: a yen band on a dollar listing is unread, not its currency",
          lv == [] and len(un) == 1, str((lv, un)))

    def found(stance, tk):
        return dr.stance_levels({"stance_raw": stance}, [tk])[0]

    check("stance: a band the sentence rules out is not an entry level",
          [found("WAIT / PASS at $162. $130–145 as a standing bid CUT.", "CLX"),
           found("WAIT-FOR (ladder kept; no chase in the $118–124 middle)", "CLX"),
           found("WAIT-FOR $4.20–4.90 is not an automatic bid", "KHC")] == [[], [], []])
    check("stance: a 'no chase' in another sentence does not drop a valid band",
          [x["band"] for x in found("First buy 0.5–1% only in $38–42. Do not chase a gap after the print.",
                                     "GIS")] == [[38.0, 42.0]])

    # Amounts and statistics once read as price levels. Read before place_levels, whose distance check drops a
    # small ratio on a $49 stock but keeps it on a $1 one.
    def raws(stance, tk="GIS"):
        return [x.get("raw") or x["band"] for x in found(stance, tk)]

    check("stance: a money total is not a level, the price beside it is",
          raws("WAIT-FOR snack revenue $40–45M, $1.2–1.4 billion of sales and 2027 capex <=$85B, then 1% NAV at <=$47")
          == ["GIS close <= 47 USD"])
    check("stance: percent ranges, multiples, days and ticket counts are not levels",
          raws("WAIT-FOR ≤1.5–2% NAV in ≤3 tickets at <=$47 with DSO <=58d and net debt/EBITDA ≤2.4×")
          == ["GIS close <= 47 USD"])
    check("stance: a statistical threshold is not a level, in any shape",
          [raws(s) for s in ("WAIT-FOR a clean readout (PFS ≤0.75 and upper CI <0.95), then only in $38–42",
                             "WAIT-FOR an HR of 0.75 or below", "WAIT-FOR HR 0.70-0.75", "WAIT-FOR p <0.05")]
          == [[[38.0, 42.0]], [], [], []])
    check("stance: a price followed by a word that only starts like a unit is still a level",
          [raws(s) for s in ("WAIT-FOR <=$47 T-bill funded", "WAIT-FOR <=$47. M&A is no gate", "BUY <=$47 – 2% NAV",
                             "WAIT-FOR <=$47–49 after the print")] == [["GIS close <= 47 USD"]] * 4)
    check("stance: a listed symbol that is also a statistic keeps its level",
          raws("WAIT-FOR CI <=270", "CI") == ["CI close <= 270 USD"])


def test_lessons():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        a, b = "DEC-20260102-110000", "DEC-20260103-110000"
        write(ddir, a, entry(a, "2026-01-02", "ENR.DE", "WAIT-FOR", "2026-03-01"))
        write(ddir, b, entry(b, "2026-01-03", "NVDA", "BUY 2%", "2026-03-01"))
        r = dr.close_entry(ddir, a, "expired — never filled", lesson="Trigger 6% below | spot never came",
                           theme="ai-power", failure_mode="trigger-never-filled")
        check("close --lesson appends one line", r["lesson"].startswith(f"- {a} | ") and "ai-power" in r["lesson"]
              and "Trigger 6% below / spot never came" in r["lesson"], r["lesson"])
        dr.close_entry(ddir, b, "closed-right — +20%", lesson="Sized at half the cap; fine", failure_mode="macro-shock")
        path = os.path.join(ddir, "LESSONS.md")
        txt = open(path, encoding="utf-8").read()
        check("LESSONS.md has a header and two lines", txt.startswith("# Lessons register") and txt.count("\n- DEC-") == 2)
        rows = dr.load_lessons(ddir)
        check("load_lessons round-trip", [(x["id"], x["tickers"], x["theme"], x["failure_mode"]) for x in rows]
              == [(a, "ENR.DE", "ai-power", "trigger-never-filled"), (b, "NVDA", "-", "macro-shock")], str(rows))
        today = datetime.date.today().isoformat()
        sel = pc.select_lessons(ddir, "ENR", today)
        check("same-name lesson comes first", [(x["id"], x["match"]) for x in sel] == [(a, "same-name"), (b, "recent")], str(sel))
        check("lessons are capped", len(pc.select_lessons(ddir, "ENR", today, max_n=1)) == 1)
        check("no lesson before its date", pc.select_lessons(ddir, "ENR", "2020-01-01") == [])
        out = pc.prior_context("ENR.DE", asof=today, prices=False, ddir=ddir, log=os.path.join(tmp, "none.md"),
                               theses=os.path.join(tmp, "theses"))
        check("prior_context carries lessons", [x["id"] for x in out["lessons"]] == [a, b])
        import decision_log as dl
        n, errs = dl.check_dir(ddir, None)
        check("decision_log check ignores LESSONS.md", n == 2 and not any("LESSONS" in e for e in errs), str(errs))
        try:
            dr.close_entry(ddir, b, "closed-right", lesson="   ")
            check("empty lesson refused", False)
        except ValueError:
            check("empty lesson refused", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- 12m P-thesis, checkpoints, skill, clusters
def steps(start, end, pts):
    """Piecewise-constant business-day closes: pts = [(from_date, price), ...] ascending."""
    idx = pd.bdate_range(start, end)
    vals = []
    for d in idx:
        v = None
        for f, px_ in pts:
            if d >= pd.Timestamp(f):
                v = px_
        vals.append(v)
    return pd.Series(vals, index=idx, dtype=float)


def test_clusters():
    check("effective_n: clusters of 3,1,1 -> 25/11", near(sc.effective_n(["a", "a", "a", "b", "c"]), 25 / 11))
    check("effective_n: all distinct -> n", near(sc.effective_n([1, 2, 3, 4]), 4.0))
    vals, cl = [1.0] * 10 + [0.0] * 10, ["a"] * 10 + ["b"] * 10
    ci = sc.cluster_bootstrap_ci(vals, cl)
    iid = sc.bootstrap_ci(vals)
    # two clusters: every resample is 0, 1/2 or 1 -> the 2.5/97.5 percentiles are the extremes
    check("cluster bootstrap with 2 clusters spans [0, 1] and is wider than i.i.d.",
          ci == [0.0, 1.0] and (iid[1] - iid[0]) < 1.0, f"{ci} {iid}")
    check("cluster bootstrap is seeded", ci == sc.cluster_bootstrap_ci(vals, cl))
    check("one cluster -> no CI", sc.cluster_bootstrap_ci([1.0, 0.0], ["a", "a"]) is None)
    st = sc._stat([1.0, 1.0, 1.0, 0.0, 0.0], clusters=["a", "a", "a", "b", "c"])
    check("_stat carries n_clusters and effective_n", st["n"] == 5 and st["n_clusters"] == 3
          and near(st["effective_n"], 2.27, 1e-9) and near(st["mean"], 0.6), str(st))


def test_attributable_breakdowns():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n")
        S, E, H = "2026-01-02", "2026-12-31", "2026-07-01"
        px = {"UP": line(S, E, 100, 200), "DOWN": line(S, E, 100, 50),
              "VWRP.L": line(S, E, 100, 120), "SPY": line(S, E, 100, 110), "IGLT.L": line(S, E, 100, 100)}
        v2 = ["- Horizon-days: 180", "- Kill: {t} weekly-close < 5 USD"]
        write(ddir, "DEC-20260102-090000", entry("DEC-20260102-090000", "2026-01-02", "UP", "BUY 2%", H,
                                                 [v2[0], v2[1].format(t="UP"), "- Run-mode: committee",
                                                  "- Model: claude-opus-5-5", "- Prompt-SHA: 73f44aea3d33",
                                                  "- Edge: analytical", "- Source: user-prompt"]))
        write(ddir, "DEC-20260102-090001", entry("DEC-20260102-090001", "2026-01-02", "DOWN", "BUY 2%", H,
                                                 [v2[0], v2[1].format(t="DOWN"), "- Run-mode: none",
                                                  "- Model: none", "- Prompt-SHA: none",
                                                  "- Edge: none", "- Source: user-prompt"]))
        write(ddir, "DEC-20260102-090002", entry("DEC-20260102-090002", "2026-01-02", "UP", "BUY 1%", H,
                                                 [v2[0], v2[1].format(t="UP"), "- Run-mode: committee",
                                                  "- Model: claude-opus-5-5", "- Edge: analytical", "- Source: screen"]))
        write(ddir, "DEC-20260102-090003", entry("DEC-20260102-090003", "2026-01-02", "DOWN", "AVOID", H))
        rep = sc.build(log, "2026-12-31", prices=make_prices(px))
        agg = rep["aggregate"]
        rows = {r["id"][-1]: r for r in rep["entries"]}
        check("score_one copies run_mode and model onto the row",
              rows["0"]["run_mode"] == "committee" and rows["0"]["model"] == "claude-opus-5-5"
              and rows["3"]["run_mode"] is None and rows["3"]["model"] is None)
        bm, bmod = agg["by_run_mode"], agg["by_model"]
        check("by_run_mode counts", bm["committee"]["hit_rate"]["n"] == 2 and bm["none"]["hit_rate"]["n"] == 1
              and bm["unrecorded"]["hit_rate"]["n"] == 1, str(bm))
        check("by_model counts incl. unrecorded and none",
              bmod["claude-opus-5-5"]["hit_rate"]["n"] == 2 and bmod["none"]["hit_rate"]["n"] == 1
              and bmod["unrecorded"]["hit_rate"]["n"] == 1, str(bmod))
        check("by_* mirror by_stance shape", set(bm["committee"]) == set(agg["by_stance"]["BUY"]))
        be, bs = agg["by_edge"], agg["by_source"]
        check("score_one copies edge and source onto the row",
              rows["0"]["edge"] == "analytical" and rows["0"]["source"] == "user-prompt"
              and rows["3"]["edge"] is None and rows["3"]["source"] is None)
        check("by_edge counts incl. none and unrecorded",
              be["analytical"]["hit_rate"]["n"] == 2 and be["none"]["hit_rate"]["n"] == 1
              and be["unrecorded"]["hit_rate"]["n"] == 1, str(be))
        check("by_source counts incl. unrecorded",
              bs["user-prompt"]["hit_rate"]["n"] == 2 and bs["screen"]["hit_rate"]["n"] == 1
              and bs["unrecorded"]["hit_rate"]["n"] == 1, str(bs))
        check("by_edge/by_source mirror by_stance shape",
              set(be["analytical"]) == set(agg["by_stance"]["BUY"]) and set(bs["screen"]) == set(agg["by_stance"]["BUY"]))
        check("breakdowns are additive: by_stance unchanged", agg["by_stance"]["BUY"]["hit_rate"]["n"] == 3)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p12m():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n")
        S, E = "2025-11-03", "2028-01-03"
        bench = steps(S, E, [(S, 100), ("2027-07-01", 120)])
        flat = steps(S, E, [(S, 100)])
        px = {"VWRP.L": bench, "SPY": flat, "IGLT.L": flat,
              # A: trailing +25% (80 -> 100), then +50% after 2027-06-30 -> 12m excess +30
              "NAMEA": steps(S, E, [(S, 80), ("2026-07-01", 100), ("2027-07-01", 150)]),
              # B: trailing -16.7% (120 -> 100), ends 90 -> excess -30
              "NAMEB": steps(S, E, [(S, 120), ("2026-07-01", 100), ("2027-07-01", 90)]),
              # C: trailing +25%, ends 110 -> excess -10 (AVOID right: < +2%)
              "NAMEC": steps(S, E, [(S, 80), ("2026-07-01", 100), ("2027-07-01", 110)]),
              # D: no history before the entry date
              "NAMED": steps("2026-11-20", E, [("2026-11-20", 100), ("2027-07-01", 110)])}
        d = "2026-11-20"
        h = "2027-11-20"
        mk = lambda n, tk, stance, v2: write(ddir, f"DEC-20261120-09000{n}", entry(
            f"DEC-20261120-09000{n}", d, tk, stance, h, ["- Run-mode: none", *v2]))
        mk(0, "NAMEA", "BUY 2%", ["- Horizon-days: 1095", "- P-thesis: 0.7", "- P-baseline: 0.6"])
        mk(1, "NAMEB", "BUY 2%", ["- Horizon-days: 365", "- P-thesis: 0.4", "- P-baseline: 0.5"])
        mk(2, "NAMEC", "AVOID", ["- Horizon-days: 1095", "- P-thesis: 0.8"])
        mk(3, "NAMED", "BUY 2%", ["- Horizon-days: 1095", "- P-thesis: 0.5"])
        mk(4, "NAMEA", "BUY 2%", ["- Horizon-days: 1095", "- P-thesis: 0.5"])
        rep = sc.build(log, "2027-12-31", prices=make_prices(px))
        rows = {r["id"][-1]: r for r in rep["entries"]}
        a = rows["0"]
        check("12m: Horizon-days 1095 is not resolved at the asof, basis 12m", a["resolved"] is False
              and a["p_thesis_basis"] == "12m" and a["horizon_end"] == "2029-11-19", str(a.get("horizon_end")))
        check("12m: P-thesis resolves at day 365 (A: 0.7 right -> 0.09; baseline 0.6 -> 0.16)",
              a["p12m"]["resolved"] and a["p12m"]["end"] == "2027-11-20" and a["p12m"]["right"] is True
              and near(a["p12m"]["excess_pct"], 30.0, 0.011) and near(a["brier"], 0.09)
              and near(a["p12m"]["brier_baseline"], 0.16), str(a["p12m"]))
        check("12m: wrong BUY (B: 0.4 -> 0.16), AVOID right on underperformance (C: 0.8 -> 0.04)",
              rows["1"]["p12m"]["right"] is False and near(rows["1"]["brier"], 0.16)
              and rows["2"]["p12m"]["right"] is True and near(rows["2"]["brier"], 0.04))
        check("12m: B (horizon 365) is not double counted", rows["1"]["resolved"] is True
              and rep["aggregate"]["brier"]["by_basis"] == {"horizon": 0, "12m": 5})
        cp = a["checkpoints"]
        check("checkpoints: 91/182/365 days, flat until 2027-06-30 then +50% vs +20%",
              all(cp[k]["elapsed"] for k in ("3m", "6m", "12m")) and near(cp["3m"]["return_gbp_pct"], 0.0)
              and near(cp["6m"]["excess_pct"], 0.0) and near(cp["12m"]["return_gbp_pct"], 50.0)
              and near(cp["12m"]["excess_pct"], 30.0) and cp["12m"]["right"] is True
              and cp["3m"]["right"] is False, str(cp))
        early = sc.build(log, "2027-03-01", prices=make_prices(px))
        e0 = [r for r in early["entries"] if r["id"].endswith("0")][0]
        check("checkpoints: only elapsed marks carry numbers; 12m P-thesis unresolved early",
              e0["checkpoints"]["3m"]["elapsed"] and not e0["checkpoints"]["6m"]["elapsed"]
              and "return_gbp_pct" not in e0["checkpoints"]["6m"] and e0["p12m"]["resolved"] is False
              and "brier" not in e0 and early["aggregate"]["skill"]["n"] == 0)
        ag = rep["aggregate"]
        # briers .09 .16 .04 .25 .25 -> mean .158 ; clusters {A:2, B, C, D}: 25/7
        check("aggregate brier over 12m rows: mean, clusters, effective_n",
              ag["brier"]["n"] == 5 and near(ag["brier"]["mean"], 0.158, 1e-4) and ag["brier"]["n_clusters"] == 4
              and near(ag["brier"]["effective_n"], 3.57, 1e-9), str(ag["brier"]))
        c12 = ag["checkpoints"]["12m"]
        # excess +30 -30 -10 -10 +30 = +10 -> mean 2.0 ; right T F T F T -> 0.6
        check("aggregate checkpoints 12m", c12["mean_excess_pct"]["n"] == 5 and near(c12["mean_excess_pct"]["mean"], 2.0, 1e-3)
              and near(c12["hit_rate"]["mean"], 0.6) and "ci95" in c12["hit_rate"], str(c12))
        sk = ag["skill"]
        check("skill: constant 0.5 and skill 1 - 0.158/0.25", sk["n"] == 5 and sk["brier_constant_0.5"] == 0.25
              and near(sk["brier_skill_vs_constant"], 0.368, 1e-3), str(sk["brier_committee"]))
        bl = sk["baseline"]
        # A: .09 vs .16 ; B: .16 vs .25 -> committee .125, baseline .205, diff -.08, skill 1 - .125/.205
        check("skill: paired baseline comparison on the 2 entries that have both", bl["n"] == 2
              and near(bl["brier_committee_same_entries"]["mean"], 0.125) and near(bl["brier_baseline"]["mean"], 0.205)
              and near(bl["paired_diff_committee_minus_baseline"]["mean"], -0.08)
              and near(bl["brier_skill_vs_baseline"], 0.39, 1e-3), str(bl))
        mo = sk["momentum_rule"]
        # A, E hit (trailing + and beat); B hit (trailing - and no beat); C miss (trailing + but no beat); D skipped
        check("skill: momentum rule 3/4, one skipped for missing history", mo["n"] == 4 and near(mo["mean"], 0.75)
              and mo["skipped"] == 1 and "momentum_12m" in rows["3"] and "skipped" in rows["3"]["momentum_12m"],
              str(mo))
        check("skill: committee hit rate on the same entries 3/5 and n<10 note", near(sk["committee_hit_rate_12m"]["mean"], 0.6)
              and "n<10" in sk["note"])
        check("caveat explains clusters", any("CLUSTER" in c for c in rep["caveats"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # P-fill: WAIT-FOR scored against a trigger firing within 90 days of the entry
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n")
        S, E = "2025-11-03", "2028-01-03"
        bench = steps(S, E, [(S, 100), ("2027-07-01", 120)])
        flat = steps(S, E, [(S, 100)])
        px = {"VWRP.L": bench, "SPY": flat, "IGLT.L": flat,
              "NAMEF": steps(S, E, [(S, 100), ("2027-01-15", 85), ("2027-01-16", 100), ("2027-07-01", 130)]),
              "NAMEG": steps(S, E, [(S, 100), ("2027-03-15", 85), ("2027-03-16", 100)]),
              "NAMEH": steps(S, E, [(S, 100), ("2027-01-15", 85), ("2027-01-16", 100)])}
        d, h = "2026-11-20", "2027-11-20"
        trg = lambda t, extra="": [f"- Trigger: {t} close <= 90 USD -> BUY{extra}"]
        mk = lambda n, tk, v2: write(ddir, f"DEC-20261120-09010{n}", entry(
            f"DEC-20261120-09010{n}", d, tk, "WAIT-FOR 0%", h, ["- Horizon-days: 1095", "- Run-mode: none", *v2]))
        # F fires 2027-01-15 (within 90d = 2027-02-18): P-fill .4 -> (0.4-1)^2 = .36 ; P-thesis .55, beats +10 -> .2025
        mk(0, "NAMEF", ["- P-thesis: 0.55", "- P-fill: 0.4", *trg("NAMEF")])
        # G dips only 2027-03-15 (after the window): P-fill .2 -> .04
        mk(1, "NAMEG", ["- P-thesis: 0.55", "- P-fill: 0.2", *trg("NAMEG")])
        # H fires in January but the `after:` suffix delays evaluation to 2027-03-01 -> not filled: P-fill .3 -> .09
        mk(2, "NAMEH", ["- P-thesis: 0.5", "- P-fill: 0.3", *trg("NAMEH", " | after: 2027-03-01")])
        rep = sc.build(log, "2027-12-31", prices=make_prices(px))
        rows = {r["id"][-1]: r for r in rep["entries"]}
        w = rows["0"]["wait_for"]
        check("P-fill: fired inside 90 days, Brier (0.4-1)^2", w["filled_in_window"] is True and w["fill_resolved"]
              and near(w["p_fill_brier"], 0.36) and w["fill_window_days"] == 90, str(w))
        check("P-fill: WAIT-FOR P-thesis scored as the 12m event, not the fill",
              near(rows["0"]["brier"], 0.2025) and rows["0"]["p12m"]["right"] is True, str(rows["0"]["p12m"]))
        check("P-fill: fired after the window does not count", rows["1"]["wait_for"]["filled_in_window"] is False
              and rows["1"]["wait_for"]["filled"] is True and near(rows["1"]["wait_for"]["p_fill_brier"], 0.04))
        check("P-fill: after: suffix respected", rows["2"]["wait_for"]["filled_in_window"] is False
              and near(rows["2"]["wait_for"]["p_fill_brier"], 0.09))
        fb = rep["aggregate"]["wait_for"]["fill_brier"]
        check("aggregate fill_brier = mean(.36, .04, .09)", fb["n"] == 3 and near(fb["mean"], 0.1633, 1e-4)
              and fb["window_days"] == 90, str(fb))
        early = sc.build(log, "2027-01-31", prices=make_prices(px))
        w = [r for r in early["entries"] if r["id"].endswith("0")][0]["wait_for"]
        check("P-fill: unresolved before 90 days have elapsed", w["fill_resolved"] is False and "p_fill_brier" not in w
              and early["aggregate"]["wait_for"]["fill_brier"]["n"] == 0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_horizon_basis_entry():
    """An entry logged before P-thesis became a 12-month event keeps the basis it was written on, its horizon."""
    tmp = tempfile.mkdtemp()
    try:
        log, did = os.path.join(tmp, "DECISION_LOG.md"), "DEC-20261112-090000"
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n")
        write(os.path.join(tmp, "decisions"), did, entry(
            did, "2026-11-12", "KO", "BUY 1.5%", "2027-05-12",
            ["- Horizon-days: 900", "- P-thesis: 0.62", "- Kill: KO weekly-close < 61 USD", "- Run-mode: committee"]))
        ents = sc.ds.parse_log(log)
        check("a 2026-11-12 entry parses and keeps the horizon basis", len(ents) == 1
              and sc.ds.p_thesis_basis(ents[0]["id"]) == "horizon" and ents[0]["v2"]["horizon_days"] == 900
              and ents[0]["v2"]["p_thesis"] == 0.62)
        S, E = "2025-11-03", "2028-01-03"
        flat = steps(S, E, [(S, 100)])
        px = {"VWRP.L": flat, "SPY": flat, "IGLT.L": flat, "KO": steps(S, E, [(S, 100), ("2027-07-01", 150)])}
        row = sc.score_one(ents[0], "2027-12-31", make_prices(px))
        check("horizon basis: no 12m resolution, not resolved before day 900", row["p_thesis_basis"] == "horizon"
              and "p12m" not in row and row["resolved"] is False and "brier" not in row)
        check("a horizon-basis entry still gets checkpoints", row["checkpoints"]["12m"]["elapsed"] is True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_forecasts_g10():
    """G-10: Forecast lines scored with Brier; bootstrap clustered by ticker, theme and entry month."""
    tmp = tempfile.mkdtemp()
    saved = sc._THEME_MAP
    try:
        ddir = os.path.join(tmp, "decisions")
        log = os.path.join(tmp, "DECISION_LOG.md")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("# legacy\n")
        S, E = "2026-11-02", "2027-12-31"
        flat = steps(S, E, [(S, 100)])
        px = {"VWRP.L": flat, "SPY": flat, "IGLT.L": flat,
              "NAMEA": steps(S, E, [(S, 100), ("2027-01-04", 130)]),   # +30% by 2027-02-18, SPY flat -> excess +30
              "NAMEB": flat}
        sc._THEME_MAP = {"NAMEA": "ai", "NAMEB": "ai"}               # injected: both names sit in one theme
        d = "2026-11-20"
        base = ["- Horizon-days: 365", "- Benchmark: SPY", "- Run-mode: none"]
        write(ddir, "DEC-20261120-090000", entry("DEC-20261120-090000", d, "NAMEA", "BUY 2%", "2027-11-20", base + [
            "- Forecast: F1 | P 0.7 | by 2027-02-18 | excess > 0",
            "- Forecast: F2 | P 0.5 | by 2027-06-30 | excess > 0"]))
        e1 = entry("DEC-20261120-090001", d, "NAMEB", "BUY 2%", "2027-11-20", base + [
            "- Forecast: F1 | P 0.4 | by 2027-02-12 | Q4 data-centre revenue >= 40bn USD at the print"])
        write(ddir, "DEC-20261120-090001", e1.replace("- Link:", "- Forecast-result: F1 | no | 2027-02-13 | 38bn\n- Link:"))
        write(ddir, "DEC-20261120-090002", entry("DEC-20261120-090002", d, "NOPX", "BUY 2%", "2027-11-20", base + [
            "- Forecast: F1 | P 0.9 | by 2027-02-18 | excess > 0"]))
        rep = sc.build(log, "2027-03-01", prices=make_prices(px))
        rows = {r["id"][-1]: r for r in rep["entries"]}
        fa = {f["id"]: f for f in rows["0"]["forecasts"]}
        check("excess forecast resolved from prices: +30% vs flat SPY, P 0.7 hit -> Brier 0.09",
              fa["F1"]["resolved"] and fa["F1"]["hit"] is True and near(fa["F1"]["excess_pct"], 30.0, 0.011)
              and near(fa["F1"]["brier"], 0.09), str(fa["F1"]))
        check("excess forecast with `by` after asof stays unresolved (no Brier, no gap)",
              fa["F2"]["resolved"] is False and fa["F2"]["brier"] is None
              and not any("forecast F2" in g for g in rows["0"]["gaps"]), str(fa["F2"]))
        fb = rows["1"]["forecasts"][0]
        check("event forecast resolved from its result line: P 0.4, no -> Brier 0.16",
              fb["kind"] == "event" and fb["resolved"] and fb["hit"] is False and near(fb["brier"], 0.16), str(fb))
        fc = rows["2"]["forecasts"][0]
        check("missing prices: unresolved plus a gap",
              fc["resolved"] is False and any("forecast F1: no GBP price window" in g for g in rows["2"]["gaps"]), str(rows["2"]["gaps"]))
        fg = rep["aggregate"]["forecasts"]
        # Brier mean = ((0.7 - 1)^2 + (0.4 - 0)^2) / 2 = (0.09 + 0.16) / 2 = 0.125; no-skill 0.25 -> skill 0.5
        check("aggregate forecasts: stated 4, resolved 2, hand-computed Brier 0.125",
              fg["n_stated"] == 4 and fg["n_resolved"] == 2 and fg["n"] == 2 and near(fg["mean"], 0.125)
              and fg["no_skill"] == 0.25 and near(fg["skill_vs_no_skill"], 0.5), str(fg))
        check("aggregate forecasts by kind", fg["by_kind"]["excess"]["n"] == 1 and near(fg["by_kind"]["excess"]["mean"], 0.09)
              and fg["by_kind"]["event"]["n"] == 1 and near(fg["by_kind"]["event"]["mean"], 0.16)
              and fg["by_kind"]["excess"]["n_stated"] == 3 and fg["by_kind"]["event"]["n_stated"] == 1, str(fg["by_kind"]))
        # two forecasts: two names (ticker clusters 2 -> n_eff 2), both in theme "ai" (1 cluster -> n_eff 1), both entered in 2026-11 (1)
        check("effective_n: ticker 2.0, theme 1.0, month 1.0 (two names, one theme, one month)",
              near(fg["effective_n"], 2.0) and fg["n_clusters"] == 2
              and near(fg["by_theme"]["effective_n"], 1.0) and fg["by_theme"]["n_clusters"] == 1
              and near(fg["by_month"]["effective_n"], 1.0) and fg["by_month"]["n_clusters"] == 1
              and fg["by_theme"]["ci95"] is None and fg["by_month"]["ci95"] is None, str(fg))
        check("rows carry theme and entry_month; an unplaced name falls back to its ticker",
              rows["0"]["theme"] == "ai" and rows["1"]["theme"] == "ai" and rows["2"]["theme"] == "NOPX"
              and rows["0"]["entry_month"] == "2026-11", str([(r["theme"], r["entry_month"]) for r in rep["entries"]]))
        # existing keys unchanged: a ticker-clustered aggregate still carries n / mean / ci95 / n_clusters / effective_n
        st = sc._vstat(rep["entries"], lambda r: 1.0)   # _vstat backs every aggregate
        check("existing aggregates keep their keys and add by_theme / by_month",
              all(k in st for k in ("n", "mean", "ci95", "n_clusters", "effective_n", "by_theme", "by_month")), str(st))

        # richer Kish check on _forecast_stats: values with 5 forecasts
        rows5 = []
        for i, (tk, th, mo) in enumerate([("A", "t1", "2026-11"), ("A", "t1", "2026-11"), ("B", "t1", "2026-11"),
                                          ("C", "t2", "2026-11"), ("D", "t2", "2026-12")]):
            rows5.append({"id": f"r{i}", "forecasts": [{"id": "F1", "kind": "event", "resolved": True, "hit": True,
                                                        "p": 0.8, "brier": 0.04, "cluster": tk, "theme": th,
                                                        "entry_month": mo}]})
        f5 = sc._forecast_stats(rows5)
        # ticker counts 2,1,1,1 -> 25/7 ; theme 3,2 -> 25/13 ; month 4,1 -> 25/17
        check("Kish effective_n by ticker, theme and month differ on one fixture",
              near(f5["effective_n"], 25 / 7, 0.006) and near(f5["by_theme"]["effective_n"], 25 / 13, 0.006)
              and near(f5["by_month"]["effective_n"], 25 / 17, 0.006)
              and f5["n_clusters"] == 4 and f5["by_theme"]["n_clusters"] == 2 and f5["by_month"]["n_clusters"] == 2, str(f5))
        # taxonomy-backed themes: the real config via portfolio_context, IBKR and Yahoo spellings
        sc._THEME_MAP = None
        check("theme_of: IBKR and Yahoo spellings map to the taxonomy cluster",
              sc.theme_of(["NVDA"]) == "ai" and sc.theme_of(["0700.HK"]) == "ai" and sc.theme_of(["ASML.AS"]) == "ai"
              and sc.theme_of(["BARC.L"]) == "financials" and sc.theme_of(["AZN"]) == "pharma")
        check("theme_of: shared theme, mixed, ticker fallback",
              sc.theme_of(["NVDA", "AMD"]) == "ai" and sc.theme_of(["NVDA", "AZN"]) == "mixed"
              and sc.theme_of(["ZZZZ"], "ZZZZ") == "ZZZZ" and sc.theme_of([]) is None)
    finally:
        sc._THEME_MAP = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_render_md():
    """The monthly issue comment: measures with n and CI, explicit n=0 for unresolved Brier, seat table."""
    stat = lambda n, m, c: {"n": n, "mean": m, "ci95": c, "note": "n<10: indicative only" if n < 10 else None}
    empty = {"n": 0, "mean": None, "ci95": None}
    rep = {"asof": "2026-12-02", "base_currency": "GBP", "primary_benchmark": "VWRP.L", "errors": None,
           "aggregate": {"resolved": 12, "open_interim": 3, "skipped": 1,
                         "directional_vs_benchmark": {"VWRP.L": {"hit_rate": stat(12, 0.5, [0.25, 0.75]),
                                                                 "mean_excess_pct": stat(12, -1.5, [-4.0, 1.0])}},
                         "passive_index_regret": stat(4, -2.0, [-6.0, 2.0]),
                         "skill": {"basis": "12m", "brier_committee": stat(11, 0.21, [0.15, 0.27]),
                                   "baseline": {"brier_committee_same_entries": empty, "brier_baseline": empty,
                                                "paired_diff_committee_minus_baseline": empty}},
                         "wait_for": {"n": 0}}}
    seat = {"runs_with_reports": 40, "seats": {
        "tail-risk": {"group": "lean_core", "runs": 38, "dissent_rate": 0.25, "dissent_and_final_went_seat_way": 0.5,
                      "fv_duplicate_rate": 0.1, "small_n": False},
        "esg": {"group": "lenses", "runs": 4, "dissent_rate": 0.0, "small_n": True}}}
    md = sc.render_md(rep, seat)
    check("render_md: hit rate with n and CI", "| Directional hit rate vs VWRP.L | 50.0% (n=12, 95% CI 25.0% to 75.0%) |" in md, md)
    check("render_md: small n is flagged", "-2.00 (n=4, 95% CI -6.00 to +2.00; n<10: indicative only)" in md, md)
    check("render_md: Brier committee shown, baseline n=0 explicit",
          "| Brier, committee (12m) | 0.210 (n=11, 95% CI 0.150 to 0.270) |" in md
          and "| Brier, single-shot baseline (P-baseline) | n=0 (nothing resolved yet) |" in md, md)
    check("render_md: no WAIT-FOR row when n=0", "WAIT-FOR" not in md, md)
    rows = [ln for ln in md.splitlines() if ln.startswith("| tail-risk") or ln.startswith("| esg")]
    check("render_md: seat table ordered by runs, small n marked",
          len(rows) == 2 and rows[0].startswith("| tail-risk | lean_core | 38 | 25% | 50% | 10% |")
          and rows[1].endswith("| yes |"), str(rows))
    check("render_md: without seat_value there is no seat section", "Seat value" not in sc.render_md(rep))


if __name__ == "__main__":
    test_primary_benchmark_from_policy()
    test_rules()
    test_clusters()
    test_p12m()
    test_forecasts_g10()
    test_attributable_breakdowns()
    test_horizon_basis_entry()
    test_scorecard()
    test_scorecard_fixes()
    test_ctce_ljpy_prices()
    test_comparison_parts()
    test_screen_parts()
    test_fx_pair_calls()
    test_legacy_stance_spellings()
    test_phpt_aiga_prices()
    test_digest()
    test_stance_level_reading()
    test_lessons()
    test_render_md()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
