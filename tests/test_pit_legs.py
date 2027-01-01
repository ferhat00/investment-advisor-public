"""Offline tests for the point-in-time fundamental legs of tools/screen_backtest.py (INV-12, part pit-legs-sec).

Facts come from recorded SEC companyfacts fragments (tests/fixtures/companyfacts/, trimmed to the tags the legs
read): GE (a restated revenue), KO (annual + quarterly filings), XOM (the old filer and the 2026 holding
company), Vodafone (a 20-F filer reporting in euro), Apple (a 7-for-1 split). Prices are simulated where a test
needs a price panel, because prices are not what is under test. No network.
Run: python tests/test_pit_legs.py
"""
import datetime
import json
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import filing_facts as ff  # noqa: E402
import pit_legs  # noqa: E402
import screen_backtest as sb  # noqa: E402
import universe_screen as us  # noqa: E402

FAILURES = []
FIX = os.path.join(ROOT, "tests", "fixtures", "companyfacts")


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def close(a, b, tol=1e-9):
    return a is not None and abs(a - b) <= tol * max(1.0, abs(b))


def rows(name):
    with open(os.path.join(FIX, name + ".json"), encoding="utf-8") as fh:
        return ff.extract_history(json.load(fh))


def ordinal(d):
    return datetime.date.fromisoformat(d).toordinal()


def test_history_keeps_restatements():
    """Goal: 'later restatements are kept as separate rows'. GE FY2017 revenue was restated twice."""
    got = sorted((r["filed"], r["value"]) for r in rows("GE_2018_2020")
                 if r["concept"] == "us-gaap:Revenues" and r["start"] == "2017-01-01" and r["end"] == "2017-12-31")
    check("extract_history: all three filings of GE FY2017 revenue survive as rows",
          got == [("2018-02-23", 122092000000), ("2019-02-26", 118243000000), ("2020-02-24", 99279000000)], str(got))


def test_only_facts_filed_before_t():
    """Goal: 'for each month-end t use only facts filed before t'."""
    f = pit_legs.Facts(rows("GE_2018_2020"))
    filing_day = ordinal("2018-02-23")
    check("a figure filed ON t is not yet known", f.flow("revenue", filing_day) is None)
    check("the day after the filing it is: FY2017 revenue 122,092m as first reported",
          f.flow("revenue", filing_day + 1)[0] == 122092000000)
    # Same fragment, cut at each month-end: the legs must not change when later filings are removed.
    full = f
    leaks = []
    for m in pd.date_range("2018-03-31", "2020-09-30", freq="ME"):
        t = m.date().toordinal()
        cut = pit_legs.Facts([r for r in rows("GE_2018_2020") if ordinal(r["filed"]) < t])
        if pit_legs.fundamentals_at(full, t) != pit_legs.fundamentals_at(cut, t):
            leaks.append(str(m.date()))
    check("legs from the full history equal legs from filings made before each month-end", not leaks, str(leaks))
    g18 = full.growth("revenue", ordinal("2019-06-28"))
    g20 = full.growth("revenue", ordinal("2020-06-30"))
    # t=2019-06-28 sees Q1 2019 YTD over Q1 2018 YTD from the Q1 2019 10-Q; t=2020-06-30 the Q1 2020 pair.
    check("GE growth differs by vintage, not by hindsight", g18 is not None and g20 is not None and g18 != g20,
          f"{g18} {g20}")


def test_ko_legs_worked_by_hand():
    """Goal: legs as the live screen defines them; flows are the last four quarters where 10-Qs exist.
    KO at 2024-06-28: FY2023 10-K (filed 2024-02-20) and the Q1 2024 10-Q. Figures in millions of USD."""
    f = pit_legs.Facts(rows("KO_2023_2024Q1"))
    out = pit_legs.fundamentals_at(f, ordinal("2024-06-28"))
    mn = 1e6
    check("fcf = (11,599 + 528 - 160) - (1,852 + 370 - 276) = 10,021", out["fcf"] == (10021 * mn, "USD"), str(out["fcf"]))
    check("roe = (10,714 + 3,177 - 3,107) / 26,429", close(out["roe"], 10784 / 26429), str(out["roe"]))
    check("rev_growth = Q1 2024 revenue / Q1 2023 - 1 = 11,300 / 10,980 - 1", close(out["rev_growth"], 11300 / 10980 - 1))
    check("gp_to_assets = (27,234 + 7,065 - 6,663) / 99,392", close(out["gp_to_assets"], 27636 / 99392))
    # GP 27,636 - SG&A (13,972 + 3,351 - 3,185 = 14,138) = 13,498; d receivables 4,244 - 4,599 = -355;
    # d inventory 4,961 - 4,727 = 234; d payables 19,425 - 15,593 = 3,832
    check("cash_op_to_assets = (13,498 + 355 - 234 + 3,832) / 99,392", close(out["cash_op_to_assets"], 17451 / 99392),
          str(out["cash_op_to_assets"]))
    # EBIT 11,311 + 2,141 - 3,367 = 10,085 over assets 99,392 - current liabilities 28,356
    check("roce = 10,085 / (99,392 - 28,356)", close(out["roce"], 10085 / 71036))
    check("neg_leverage = -(35,104 + 1,392) / 99,392", close(out["neg_leverage"], -36496 / 99392))
    check("neg_net_issuance = -(4,307,955,307 / 4,324,578,189 - 1)",
          close(out["neg_net_issuance"], -(4307955307 / 4324578189 - 1)), str(out["neg_net_issuance"]))
    check("shares are the 2024-04-30 cover count, filed on the 10-Q/A of 2024-05-30, a reported count",
          out["shares"] == (4307955307.0, ordinal("2024-04-30"), ordinal("2024-05-30"), "count"), str(out["shares"]))
    before_q1 = pit_legs.fundamentals_at(f, ordinal("2024-04-15"))
    check("before the Q1 10-Q the flows are the FY2023 annual figures: fcf 11,599 - 1,852 = 9,747",
          before_q1["fcf"] == (9747 * mn, "USD"), str(before_q1["fcf"]))


def test_annual_only_filer_stays_annual():
    """Goal: 20-F filers are annual only. Vodafone FY2022 (to March 2022) 20-F filed 2022-06-16, in euro."""
    f = pit_legs.Facts(rows("VOD_20F_2019_2022"))
    out = pit_legs.fundamentals_at(f, ordinal("2022-06-30"))
    # operating cash flow 18,081 - (PP&E 5,798 + intangibles 3,262) = 9,021 million EUR
    check("20-F: fcf is the annual figure, capex includes intangibles", out["fcf"] == (9021e6, "EUR"), str(out["fcf"]))
    check("the 6-K results release of 2022-05-31 is not a source before the 20-F",
          pit_legs.fundamentals_at(f, ordinal("2022-06-10"))["fcf"] == (17215e6 - (5413e6 + 3227e6), "EUR"))


def test_fcf_yield_converts_currency():
    """Goal: 'convert their reporting currency to the price currency for FCF yield'. Vodafone: EUR cash flow,
    London price in pence. Yahoo closes on 2022-06-30: 126.66p, 1.047768 USD per euro and 1.216086 USD per pound."""
    f = pit_legs.Facts(rows("VOD_20F_2019_2022"))
    ts = pd.Timestamp("2022-06-30")
    fu = pit_legs.fundamentals_at(f, ts.date().toordinal())
    raw = pd.DataFrame({"Close": [126.66], "Stock Splits": [0.0]}, index=[ts])
    raw.attrs["quote_units"] = "GBp"
    fx = {"EUR": pd.Series([1.047768], index=[ts]), "GBP": pd.Series([1.216086], index=[ts])}
    got = sb.fcf_yield(fu["fcf"], fu["shares"], raw, fx, "VOD.L", ts)
    want = 9021e6 * (1.047768 / 1.216086) / (28816835778 * 1.2666)
    check("fcf_yield: EUR flow over a pence-quoted market cap", close(got, want, 1e-9), f"{got} vs {want}")
    check("fcf_yield: no exchange rate, no yield", sb.fcf_yield(fu["fcf"], fu["shares"], raw, {}, "VOD.L", ts) is None)


def test_split_basis():
    """Apple's 7-for-1 split of 2014-06-09: a share count from before it is on the old basis."""
    f = pit_legs.Facts(rows("AAPL_2014_2015"))
    t = ordinal("2015-03-31")
    splits = pd.Series([7.0], index=[pd.Timestamp("2014-06-09")])
    raw = pd.DataFrame({"Close": 31.0, "Stock Splits": 0.0}, index=pd.bdate_range("2015-03-02", "2015-04-10"))
    raw = pd.concat([raw, pd.DataFrame({"Close": np.nan, "Stock Splits": splits.values}, index=splits.index)]).sort_index()
    fu = pit_legs.fundamentals_at(f, t, lambda a, b: sb.split_factor(raw, a, b))
    # 891,989,000 on 2014-01-10 is 6,243,923,000 after the split; now 5,824,748,000 -> +6.7% net buyback
    check("net issuance puts the year-ago count on today's basis",
          close(fu["neg_net_issuance"], -(5824748000 / (891989000 * 7) - 1)), str(fu["neg_net_issuance"]))
    unadj = pit_legs.fundamentals_at(f, t)
    check("no split table: a 6.5x count ratio is a wrong scale, so issuance is unknown, not a 550% buyback",
          unadj["neg_net_issuance"] is None, str(unadj["neg_net_issuance"]))
    # Price series are on today's basis, so a count taken in 2015 is restated by the 4-for-1 of 2020-08-31 (not by
    # the 7-for-1 of 2014, which the count already reflects): market cap 5,824,748,000 x 4 x 31.0
    later = pd.concat([raw, pd.DataFrame({"Close": [np.nan], "Stock Splits": [4.0]}, index=[pd.Timestamp("2020-08-31")])])
    got = sb.fcf_yield(fu["fcf"], fu["shares"], later.sort_index(), {}, "AAPL", pd.Timestamp("2015-03-31"))
    check("fcf_yield: market cap restated for splits after the share count date",
          close(got, 59962e6 / (5824748000 * 4 * 31.0)), str(got))
    check("split_factor counts only splits after the date", sb.split_factor(raw, ordinal("2014-01-10"), None) == 7.0
          and sb.split_factor(raw, ordinal("2014-06-10"), None) == 1.0)


def test_predecessor_filer():
    """Goal: 'XOM's ticker now points to a 2026 holding company; its history is under the old Exxon Mobil filer'."""
    filers = sb.load_filers()
    check("XOM maps to the holding company and the old filer", filers["XOM"]["ciks"] == [2115436, 34088], str(filers["XOM"]))
    t = ordinal("2012-06-29")
    holding = pit_legs.Facts(rows("XOM_holding_2026"))
    both = pit_legs.Facts(rows("XOM_holding_2026") + rows("XOM_old_2011_2013"))
    check("the holding company alone has no 2012 history", pit_legs.fundamentals_at(holding, t)["fcf"] is None)
    # FY2011 55,345 + Q1 2012 19,287 - Q1 2011 16,856 less capex 30,975 + 7,843 - 7,051
    want = (55345 + 19287 - 16856) - (30975 + 7843 - 7051)
    check("with the predecessor, 2012 fcf is read: 26,009m", pit_legs.fundamentals_at(both, t)["fcf"] == (want * 1e6, "USD"))


def test_mapping_covers_the_universe():
    """Goal: 90 US names plus 28 UK/EU 20-F filers are tested; the other 53 are listed untested."""
    filers = sb.load_filers()
    uni, _ = us.load_universe(us.DEFAULT_UNIVERSE)
    mapped = [t for t in uni if t in filers]
    forms = [filers[t]["form"] for t in mapped]
    check("118 mapped: 90 US 10-K filers and 28 20-F filers", len(mapped) == 118 and forms.count("10-K") == 90
          and forms.count("20-F") == 28, f"{len(mapped)} {forms.count('10-K')} {forms.count('20-F')}")
    check("every mapped ticker is in the universe", set(filers) <= set(uni), str(set(filers) - set(uni)))
    check("every 10-K filer is a US name and every 20-F filer is not", all(
        (filers[t]["form"] == "10-K") == (uni[t]["region"] == "US") for t in mapped))
    check("banks and insurers are flagged, industrials are not", filers["JPM"]["financial"] and filers["UNH"]["financial"]
          and filers["HSBA.L"]["financial"] and not filers["XOM"]["financial"] and not filers["AAPL"]["financial"])


# ---------------------------------------------------------------- the pipeline
def sim_panel(n=12, seed=3):
    """Prices January 2022 - December 2024 for n names, each given KO's recorded filings with net income scaled so the
    ROE leg differs by name. The scaling is a stand-in for twelve different companies."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", "2024-12-31")
    names = [f"N{i:02d}" for i in range(n)]
    px = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (len(idx), n)), axis=0)), index=idx, columns=names)
    scale = {t: 0.5 + 0.1 * i for i, t in enumerate(names)}
    base = rows("KO_2023_2024Q1")
    facts = {t: [dict(r, value=r["value"] * scale[t]) if r["metric"] == "net_income" else r for r in base]
             for t in names}
    raw = {t: pd.DataFrame({"Close": px[t].values, "Stock Splits": 0.0}, index=px.index) for t in names}
    filers = {t: {"ciks": [1], "form": "10-K", "sic": 2086, "financial": i < 2} for i, t in enumerate(names)}
    return px, filers, facts, raw


def test_pipeline_cuts_and_no_lookahead():
    px, filers, rows_by, raw = sim_panel()
    facts = {t: pit_legs.Facts(r) for t, r in rows_by.items()}
    res = sb.fundamental_backtest(px, filers, facts, raw, {})
    check("four cuts are reported", set(res) == {"us_10k", "all_sec", "us_10k_ex_financials", "all_sec_ex_financials"})
    check("ex-financials cut drops the two flagged names", res["us_10k"]["names_in_cut"] == 12
          and res["us_10k_ex_financials"]["names_in_cut"] == 10)
    check("all_sec starts no earlier than April 2018", res["all_sec"]["first_month"] >= "2018-04-01")
    m = res["us_10k"]["by_month"][0]
    check("a month row holds counts and ICs, never values", set(m) == {"month_end", "n", "ic"})
    check("roe is a leg with all twelve names every scored month",
          all(r["n"]["roe"] == 12 for r in res["us_10k"]["by_month"]))
    ts_i = int(np.searchsorted(px.index, pd.Timestamp("2024-06-28")))
    legs = sb.month_legs(px, ts_i, facts, raw, {})
    order = sorted(legs, key=lambda t: legs[t]["roe"])
    check("net income scaled 0.5 + 0.1 i gives ROE that rises with i: N00 lowest, N11 highest",
          order == [f"N{i:02d}" for i in range(12)], str(order))
    # A later filing with wild numbers must not move any earlier month.
    wild = []
    for i, r in enumerate(rows_by.values()):
        # a September restatement that turns the ROE ranking upside down
        wild.append([dict(x) for x in r] + [dict(x, value=x["value"] * 100 / (i + 1), filed="2024-09-20")
                                            for x in r if x["metric"] == "net_income" and x["filed"] >= "2024-05-01"])
    facts2 = {t: pit_legs.Facts(r) for t, r in zip(rows_by, wild)}
    res2 = sb.fundamental_backtest(px, filers, facts2, raw, {})
    early = lambda r: [row for row in r["us_10k"]["by_month"] if row["month_end"] < "2024-09-20"]  # noqa: E731
    check("filings made in September leave every earlier month unchanged", early(res) == early(res2)
          and len(early(res)) > 0)
    check("but they do change a later month, so a leak would show", res["us_10k"]["by_month"] != res2["us_10k"]["by_month"])


def test_composites_use_the_live_functions():
    """Goal: composites 'as the live screen defines them (zscore_vs_peers, qmj_peers)'. Three names, hand-worked:
    ROE 10/20/30 pct and growth 1/2/3 pct give equal-weight z of -1.22, 0, +1.22 for each, so with the price
    legs held equal the factor composite ranks them 0 < 1 < 2."""
    legs = {t: {"roe": r, "rev_growth": g, "fcf_yield": y, "_mom_pct": 5.0, "_vol_pct": 20.0, "gp_to_assets": r}
            for t, r, g, y in (("A", 0.10, 0.01, 0.02), ("B", 0.20, 0.02, 0.04), ("C", 0.30, 0.03, 0.06))}
    legs["D"] = {"fcf_yield": 0.02, "_mom_pct": 5.0, "_vol_pct": 20.0, "gp_to_assets": 0.10}
    comp = sb.composites(legs)
    f = comp["factor_composite"]
    check("D has no ROE or growth: scored 0%, as the live screen does, so below A (10% ROE, 1% growth)",
          f["D"] < f["A"], str(f))
    check("factor composite ranks A < B < C", f["A"] < f["B"] < f["C"], str(f))
    check("composite z is centred (mean 0)", abs(sum(f.values())) < 1e-9)
    check("blend is the 50/50 of the two re-standardised composites", close(
        comp["screen_score"]["C"], 0.5 * f["C"] + 0.5 * comp["quality_composite"]["C"]))


def test_build_gaps_untested_and_unchanged_price_only():
    """Goal: a failed fetch is a gaps entry; names with no SEC filing are untested; the price-only legs and the
    audit's statistics-only rule are unchanged."""
    px, filers, rows_by, raw = sim_panel()
    master = pd.DataFrame({t: px[t] for t in px.columns})
    long_idx = pd.bdate_range("2008-01-01", "2024-12-31")
    rng = np.random.default_rng(5)
    master = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (len(long_idx), 13)), axis=0)),
                          index=long_idx, columns=list(px.columns) + ["NOSEC.L"])

    def fetch_prices(t, years):
        return master[t][master.index >= master.index.max() - pd.DateOffset(years=int(years))]

    uni = {t: {} for t in master.columns}
    off = sb.build(uni, years=10, asof="2026-12-30", fetch_prices=fetch_prices)
    flt = {t: dict(f) for t, f in filers.items()}

    def facts_for(ciks, _i=iter(rows_by)):
        t = next(_i)
        if t == "N03":
            raise RuntimeError("HTTP Error 503")
        return rows_by[t]

    on = sb.build(uni, years=10, asof="2026-12-30", fetch_prices=fetch_prices,
                  fundamentals={"filers": flt, "fetch_facts": facts_for,
                                "fetch_raw": lambda t, years: raw.get(t, pd.DataFrame({"Close": [], "Stock Splits": []})),
                                "fetch_fx": lambda pair, years: pd.Series(1.0, index=master.index)})
    check("price-only statistics identical with the longer fundamental window", off["stats"] == on["stats"]
          and off["verdict"] == on["verdict"] and off["by_month"] == on["by_month"])
    fund = on["fundamental"]
    check("a failed companyfacts fetch is a gaps entry and the name is not tested",
          any(g.startswith("N03:") and "companyfacts failed" in g for g in on["gaps"]) and fund["n_tested"] == 11,
          str(on["gaps"]))
    check("audit names the tested filers with no usable share count today (KO's last count is from 2024)",
          len(fund["no_usable_share_count_today"]) == 11 and "No usable share count" in sb.render(on),
          str(fund["no_usable_share_count_today"]))
    check("a name with no SEC filer is listed untested", fund["untested"] == ["NOSEC.L"], str(fund["untested"]))
    text_on, text_off = sb.render(on), sb.render(off)
    check("show: the workflow summary lists each cut and the untested count",
          all(f"[{c}]" in text_on for c in fund["cuts"]) and "1 untested" in text_on, text_on[-300:])
    check("show: an audit without fundamentals still renders", "Not tested: the fundamental legs" in text_off)
    blob = json.dumps(on)
    check("audit holds statistics and month lists, no prices or filing values",
          "Close" not in blob and "10714000000" not in blob and "27234000000" not in blob and set(fund["cuts"]["us_10k"]) >= {"stats", "by_month", "verdicts"})


def shares_at(name, day):
    return pit_legs.Facts(rows(name)).shares(ordinal(day))


def test_scaled_and_wrong_counts_are_dropped():
    """Review finding: counts tagged in millions or for one class gave market caps 17,000-40,000x too large."""
    check("RELX FY2017 20-F tags 2,123.6 (millions) and no weighted average yet: no count, not 2,123 shares",
          shares_at("RELX_20F_shares", "2018-09-28") is None)
    got = shares_at("RELX_20F_shares", "2019-03-29")
    check("RELX FY2018 cover count of 1,961,889,715 is used once filed", got and got[0] == 1961889715.0, str(got))
    # Salesforce's 10-Q for April 2011 gives 133.9 where 133,900,000 was meant; weighted average then 130.2m
    got = shares_at("CRM_2011_shares", "2011-07-29")
    check("CRM 133.9 is dropped and the January 2011 count of 132.9m stands", got and got[0] == 132.9e6, str(got))
    check("CRM 135.5m from the 10-Q filed 2011-09-06 is used after it", shares_at("CRM_2011_shares", "2011-09-30")[0] == 135.5e6)


def test_restated_counts_and_spinoffs():
    """Review finding: Alphabet restated its counts for the 20-for-1 split of 2022-07-18; Abbott's 2013 spin-off of
    AbbVie is in Yahoo's split table as 2.084 but did not change Abbott's share count."""
    f = pit_legs.Facts(rows("GOOGL_2022_shares"))
    raw = pd.DataFrame({"Close": 100.0, "Stock Splits": 0.0}, index=pd.bdate_range("2021-06-01", "2022-12-30"))
    raw.loc["2022-07-18", "Stock Splits"] = 20.0
    t = ordinal("2022-09-30")
    s0 = f.shares(t)
    check("Alphabet's count filed 2022-07-27 is the post-split 13,078m", s0[0] == 13078e6, str(s0))
    check("a market cap from it takes no further split", close(sb.split_factor(raw, s0[2], None), 1.0))
    fu = pit_legs.fundamentals_at(f, t, lambda a, b: sb.split_factor(raw, a, b))
    # 13,078m now against 667.637m a year before x 20 split = 13,352.7m: a 2.1% buyback
    check("net issuance: the year-ago count is put on the new basis, 13,078 / (667.637 x 20) - 1",
          close(fu["neg_net_issuance"], -(13078e6 / (667.637e6 * 20) - 1)), str(fu["neg_net_issuance"]))
    restated = pit_legs.fundamentals_at(f, ordinal("2022-12-30"), lambda a, b: sb.split_factor(raw, a, b))
    check("a year-ago count already restated by the filer is not split again (Q3: 12,971m vs 13,242m)",
          abs(restated["neg_net_issuance"]) < 0.05, str(restated["neg_net_issuance"]))
    fa = pit_legs.Facts(rows("ABT_2013_shares"))
    spin = pd.DataFrame({"Close": 30.0, "Stock Splits": 0.0}, index=pd.bdate_range("2012-06-01", "2013-12-31"))
    spin.loc["2013-01-02", "Stock Splits"] = 2.084
    fu = pit_legs.fundamentals_at(fa, ordinal("2013-08-30"), lambda a, b: sb.split_factor(spin, a, b))
    check("Abbott: the 2.084 spin-off is no split, so the count change is the reported 1,554m / 1,569m",
          close(fu["neg_net_issuance"], -(1554125355 / 1569333729 - 1)), str(fu["neg_net_issuance"]))


def test_table_split_ignored_when_counts_agree():
    """A split-table entry that the two counts do not show (restated counts, spin-off) must not move issuance."""
    f = pit_legs.Facts(rows("KO_2023_2024Q1"))
    fu = pit_legs.fundamentals_at(f, ordinal("2024-06-28"), lambda a, b: 2.0)
    check("KO counts 4,307.96m vs 4,324.58m already agree: a table factor of 2 is not applied",
          close(fu["neg_net_issuance"], -(4307955307 / 4324578189 - 1)), str(fu["neg_net_issuance"]))


def test_market_cap_across_a_spin_off():
    """Yahoo's close is adjusted for the AbbVie spin-off (2.084 on 2013-01-02), so a count taken before it is
    restated by it: Abbott's market cap at the end of 2012, from the September count, is 1,580.7m x 2.084 x 30 on today's basis,
    not 1,580.7m x 30."""
    f = pit_legs.Facts(rows("ABT_2013_shares"))
    ts = pd.Timestamp("2012-12-31")
    raw = pd.DataFrame({"Close": 30.0, "Stock Splits": 0.0}, index=pd.bdate_range("2012-06-01", "2013-12-31"))
    raw.loc["2013-01-02", "Stock Splits"] = 2.084
    s0 = f.shares(ts.toordinal())
    got = sb.fcf_yield((5e9, "USD"), s0, raw, {}, "ABT", ts)
    check("ABT market cap carries the 2.084 spin-off factor: 1,580,667,737 (September 2012 count) x 2.084 x 30",
          close(got, 5e9 / (1580667737 * 2.084 * 30.0)), str(got))


def test_wrong_scale_counts_and_averages():
    """Review findings: McDonald's tags its weighted average in millions (713.4), ConocoPhillips in thousands,
    Berkshire counts Class A shares, British American Tobacco tags 2.5e15; none may give a yield or issuance."""
    got = shares_at("MCD_2024_2025_shares", "2025-11-28")
    check("McDonald's keeps its cover count of 712.2m, though the average is 713.4", got and got[0] == 712154350.0, str(got))
    ts = pd.Timestamp("2025-11-28")
    raw = pd.DataFrame({"Close": 300.0, "Stock Splits": 0.0}, index=pd.bdate_range("2025-01-02", "2025-12-31"))
    y = sb.fcf_yield((7.0e9, "USD"), got, raw, {}, "MCD", ts)
    check("McDonald's FCF yield is 7.0bn / (712.2m x 300)", close(y, 7.0e9 / (712154350.0 * 300.0)), str(y))
    cop = shares_at("COP_2015_2016_shares", "2016-03-31")
    raw = pd.DataFrame({"Close": 40.0, "Stock Splits": 0.0}, index=pd.bdate_range("2015-01-02", "2016-12-30"))
    check("ConocoPhillips' cover count of 1,236,202,726 stands against an average of 1.24m (in thousands)",
          cop and cop[0] == 1236202726.0 and cop[3] == "count", str(cop))
    y = sb.fcf_yield((5e9, "USD"), cop, raw, {}, "COP", pd.Timestamp("2016-03-31"))
    check("ConocoPhillips' FCF yield is 5.0bn / (1,236.2m x 40)", close(y, 5e9 / (1236202726.0 * 40.0)), str(y))
    brk = shares_at("BRK_2010_2012_shares", "2010-09-30")
    raw = pd.DataFrame({"Close": 75.0, "Stock Splits": 0.0}, index=pd.bdate_range("2010-01-04", "2010-12-31"))
    check("Berkshire's 976,414 Class A shares at the B price is a $73m market cap: no FCF yield",
          sb.fcf_yield((9e9, "USD"), brk, raw, {}, "BRK-B", pd.Timestamp("2010-09-30")) is None, str(brk))
    bti = pit_legs.Facts(rows("BTI_20F_2019_2020_shares"))
    got = bti.shares(ordinal("2020-04-30"))
    check("the 2.46e15 count is dropped and the 2,456,415,884 count of the same company stands",
          got and got[0] == 2456415884.0, str(got))


def test_dual_listed_groups_use_the_group_average():
    """Review finding: Unilever's cover counts before 2020 are the PLC's 1.17bn against about 2.6bn for the group,
    and Rio Tinto's the plc's 1.29bn against a group average of 1.72bn. config/sec_filers.json pins both names."""
    cfg = sb.load_filers()
    check("config pins Rio Tinto and Unilever to the weighted average",
          cfg["RIO.L"].get("share_basis") == "wavg" and cfg["ULVR.L"].get("share_basis") == "wavg")
    plc = pit_legs.Facts(rows("ULVR_20F_shares"))
    grp = pit_legs.Facts(rows("ULVR_20F_shares"), "wavg")
    t = ordinal("2020-03-31")
    check("without the pin, March 2020 reads the PLC count of 1,168,530,650", plc.shares(t)[0] == 1168530650.0, str(plc.shares(t)))
    check("with it, the FY2019 group weighted average of 2,616.5m", grp.shares(t)[0] == 2616.5e6 and grp.shares(t)[3] == "wavg",
          str(grp.shares(t)))
    out = pit_legs.fundamentals_at(grp, ordinal("2021-03-31"))
    check("Unilever's issuance across the 2020 unification is about zero, not -125%",
          abs(out["neg_net_issuance"]) < 0.01, str(out["neg_net_issuance"]))
    rio = pit_legs.Facts(rows("RIO_20F_shares"), "wavg").shares(ordinal("2019-09-30"))
    check("Rio Tinto's FY2018 group average of 1,719.3m", rio[0] == 1719.3e6, str(rio))


def test_consolidation_is_not_a_buyback():
    """Review finding: Honeywell's 1-for-2 share consolidation of June 2026 halves its count (635.7m to 316.9m); no
    split table entry shows it, and a 50% buyback is ten times any real one in the data."""
    f = pit_legs.Facts(rows("HON_2025_2026_shares"))
    before = pit_legs.fundamentals_at(f, ordinal("2026-03-31"))
    after = pit_legs.fundamentals_at(f, ordinal("2026-07-31"))
    check("before the consolidation issuance is the reported 2% buyback", close(before["neg_net_issuance"], 0.0219148, 1e-4),
          str(before["neg_net_issuance"]))
    check("after it, the halved count leaves issuance unknown, not +50%", after["neg_net_issuance"] is None,
          str(after["neg_net_issuance"]))


def test_a_count_filed_twice_is_not_summed():
    """Chevron's Q1 2022 10-Q and its 10-Q/A of the same day both carry 1,964,813,456: one count, not 3.9bn."""
    got = shares_at("CVX_2022_shares", "2022-05-31")
    check("Chevron's count is 1,964,813,456, not twice that", got and got[0] == 1964813456.0, str(got))


def test_issuance_ratio_beyond_four_is_unknown():
    """BATS' count jumped 2.4e15 against 2.3e9 in the same filings; Apple's 7-for-1 with no split table is the
    recorded case of a real ratio: 5,824.7m / 892.0m = 6.5, which the table must explain."""
    f = pit_legs.Facts(rows("AAPL_2014_2015"))
    out = pit_legs.fundamentals_at(f, ordinal("2015-03-31"))
    check("a 6.5x year-on-year count with no explaining split leaves issuance blank", out["neg_net_issuance"] is None)


def test_capex_aliases():
    """Review finding: Lilly, Verizon, SAP and Rio Tinto file capex under tags outside the common list."""
    present = set(ff.HISTORY_CONCEPTS["capex"])
    for tag in ("us-gaap:PaymentsToAcquireOtherPropertyPlantAndEquipment", "us-gaap:PaymentsToAcquireOtherProductiveAssets",
                "ifrs-full:PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwillInvestmentPropertyAndOtherNoncurrentAssets"):
        check(f"capex reads {tag.split(':')[1]}", tag in present)
    check("the combined IFRS line is not also read as intangibles",
          not any("Intangible" in t and "Property" in t for t in ff.HISTORY_CONCEPTS["capex_intangibles"]))
    check("the live concept list is untouched", len(ff.CONCEPTS["capex"]) == 4)


def test_weighted_average_fallback_and_net_income_aliases():
    """Review finding: Mastercard tags net income ProfitLoss from 2018 and its cover count disappears from
    companyfacts, so the weighted-average count and the alias must carry ROE, FCF yield and issuance."""
    f = pit_legs.Facts(rows("MA_2018_2019"))
    out = pit_legs.fundamentals_at(f, ordinal("2019-03-29"))
    s = out["shares"]
    check("with no recent count, shares are the FY2018 weighted average, marked wavg", s and s[3] == "wavg" and s[0] == 1041e6, str(s))
    check("ROE is read for 2019 from ProfitLoss / NetIncomeLoss", out["roe"] is not None and 0.5 < out["roe"] < 2.0, str(out["roe"]))
    # 1,067m a year earlier on the same basis
    check("net issuance compares average with average: -(1,041 / 1,067 - 1)",
          close(out["neg_net_issuance"], -(1041e6 / 1067e6 - 1)), str(out["neg_net_issuance"]))


def test_debt_totals_and_current_only():
    """Review finding: Shell tags long-term and current borrowings apart; a current portion alone must not read as
    near-zero leverage."""
    f = pit_legs.Facts(rows("SHEL_20F_debt"))
    out = pit_legs.fundamentals_at(f, ordinal("2023-06-30"))
    check("Shell: -(74,794 + 9,001) / 443,024 total assets", close(out["neg_leverage"], -83795 / 443024), str(out["neg_leverage"]))
    cur_only = [r for r in rows("SHEL_20F_debt") if r["metric"] in ("debt_current", "total_assets")]
    out = pit_legs.fundamentals_at(pit_legs.Facts(cur_only), ordinal("2023-06-30"))
    check("only the current portion found: the leg is blank, not near zero", out["neg_leverage"] is None, str(out["neg_leverage"]))


def test_fetches_are_retried():
    """Review finding: a transient SEC or Yahoo failure dropped a name for the month."""
    import edgar_filings as ef
    import common
    calls = []
    real_get, real_sleep = ef._edgar_get, common.time.sleep
    with open(os.path.join(FIX, "KO_2023_2024Q1.json"), encoding="utf-8") as fh:
        cf = json.load(fh)

    def flaky(url, ttl=None):
        calls.append(url)
        if len(calls) == 1:
            raise RuntimeError("HTTP Error 503")
        return cf
    ef._edgar_get, common.time.sleep = flaky, lambda s: None
    try:
        got = sb.fetch_facts_default([21344])
    finally:
        ef._edgar_get, common.time.sleep = real_get, real_sleep
    check("one 503 then success: rows come back after a second call", len(calls) == 2 and len(got) > 100, str(len(calls)))


for fn in (test_history_keeps_restatements, test_only_facts_filed_before_t, test_ko_legs_worked_by_hand,
           test_annual_only_filer_stays_annual, test_fcf_yield_converts_currency, test_split_basis,
           test_predecessor_filer, test_mapping_covers_the_universe, test_pipeline_cuts_and_no_lookahead,
           test_composites_use_the_live_functions, test_build_gaps_untested_and_unchanged_price_only,
           test_scaled_and_wrong_counts_are_dropped, test_restated_counts_and_spinoffs, test_table_split_ignored_when_counts_agree, test_market_cap_across_a_spin_off,
           test_wrong_scale_counts_and_averages, test_consolidation_is_not_a_buyback, test_dual_listed_groups_use_the_group_average, test_a_count_filed_twice_is_not_summed, test_issuance_ratio_beyond_four_is_unknown, test_capex_aliases,
           test_weighted_average_fallback_and_net_income_aliases, test_debt_totals_and_current_only,
           test_fetches_are_retried):
    fn()
if FAILURES:
    print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
    sys.exit(1)
print("\nall ok")
