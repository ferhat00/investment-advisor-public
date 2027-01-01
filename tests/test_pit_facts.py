"""Offline tests for point-in-time XBRL facts, latest()/latest_guided(), asof validation, the
quarterly staleness check, the edgar_facts recipe job and sector_screen suffix / window handling.

No network: companyfacts is a fixture, dates are injected.
Run: python tests/test_pit_facts.py
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import pandas as pd  # noqa: E402

import filing_facts as ff  # noqa: E402
import market_data as md  # noqa: E402
import pack_recipes  # noqa: E402
import sector_screen as ss  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"{'ok' if cond else 'FAIL':4s}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def row(val, start, end, filed, form, fy=2027, fp="Q2"):
    return {"val": val, "start": start, "end": end, "filed": filed, "form": form, "fy": fy, "fp": fp,
            "accn": "0001-26-000001"}


def _cf(ocf_rows, rev_rows=None):
    facts = {"us-gaap": {"NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": ocf_rows}}}}
    if rev_rows is not None:
        facts["us-gaap"]["Revenues"] = {"units": {"USD": rev_rows}}
    return {"entityName": "T", "facts": facts}


def get(out, m, p):
    return next((r for r in out if r["metric"] == m and r["period"] == p), None)


# --------------------------------------------------------------------------- 1. YTD -> quarter
def test_ytd_quarters():
    q1 = row(100, "2026-02-01", "2026-04-30", "2026-05-20", "10-Q", fp="Q1")
    q2ytd = row(260, "2026-02-01", "2026-07-31", "2026-08-20", "10-Q")      # 181 days: YTD
    q3ytd = row(450, "2026-02-01", "2026-10-31", "2026-11-20", "10-Q", fp="Q3")
    cf = _cf([q1, q2ytd, row(50, "2025-02-01", "2025-04-30", "2025-05-20", "10-Q", fp="Q1")],
             rev_rows=[row(90, "2026-05-01", "2026-07-31", "2026-08-20", "10-Q")])
    out = ff.extract_companyfacts(cf, 1234)
    ocf = get(out, "operating_cash_flow", "quarter")
    check("ytd: Q2 quarter = YTD(Q2) - YTD(Q1)", ocf is not None and ocf["value"] == 160
          and ocf["period_end"] == "2026-07-31", str(ocf))
    check("ytd: derived fact is marked, still basis=reported, XBRL locator",
          ocf["derivation"] == "ytd_difference" and ocf["basis"] == "reported"
          and ocf["locator"].startswith("XBRL") and "ytd_difference" in ocf["locator"]
          and ocf["ytd_value"] == 260 and ocf["prior_ytd_value"] == 100 and ocf["prior_ytd_end"] == "2026-04-30")
    check("ytd: derived output passes the schema validator", ff.validate(out) == [], str(ff.validate(out)))
    check("ytd: a plain 90-day fact has no derivation", "derivation" not in get(out, "revenue", "quarter"))
    # Q3: YTD 9 months minus YTD 6 months (not Q1)
    cf3 = _cf([q1, q2ytd, q3ytd])
    o3 = get(ff.extract_companyfacts(cf3, 1234), "operating_cash_flow", "quarter")
    check("ytd: Q3 quarter = YTD(9m) - YTD(6m)", o3["value"] == 190 and o3["period_end"] == "2026-10-31", str(o3))
    # first quarter: the 90-day fact is the YTD value
    o1 = get(ff.extract_companyfacts(_cf([q1]), 1234), "operating_cash_flow", "quarter")
    check("ytd: first quarter is reported as is", o1["value"] == 100 and "derivation" not in o1)
    # prior leg missing -> distinct ytd period, never a wrong quarter
    oy = ff.extract_companyfacts(_cf([q2ytd]), 1234)
    check("ytd: missing prior leg emits period 'ytd', no quarter",
          get(oy, "operating_cash_flow", "quarter") is None
          and get(oy, "operating_cash_flow", "ytd")["value"] == 260, str(oy))
    check("ytd: ytd fact validates", ff.validate(oy) == [])
    # point in time: Q2 10-Q filed after asof -> Q1 only, and Q3 leg filed later is ignored
    pit = ff.extract_companyfacts(cf3, 1234, asof="2026-08-31")
    check("ytd: asof filters both legs (Q3 YTD filed 2026-11-20 is invisible)",
          get(pit, "operating_cash_flow", "quarter")["value"] == 160)
    pit2 = ff.extract_companyfacts(cf3, 1234, asof="2026-08-01")
    check("ytd: asof before the Q2 filing returns Q1", get(pit2, "operating_cash_flow", "quarter")["value"] == 100)
    pit3 = ff.extract_companyfacts(_cf([q1, q2ytd]), 1234, asof="2026-06-01")
    check("ytd: prior leg filed <= asof but ytd leg later -> not used", get(pit3, "operating_cash_flow", "quarter")["period_end"] == "2026-04-30")


def test_quarter_gaps():
    stale_q1 = row(100, "2026-02-01", "2026-04-30", "2026-05-20", "10-Q", fp="Q1")
    # revenue has the Q2 quarter; the cash-flow line only has a Q1 value and a Q2 row 10-K-formed (ignored)
    cf = _cf([stale_q1], rev_rows=[row(90, "2026-05-01", "2026-07-31", "2026-08-20", "10-Q")])
    out = ff.extract_companyfacts(cf, 1234)
    gaps = ff.quarter_gaps(out)
    check("gaps: stale quarter flagged per metric", len(gaps) == 1 and gaps[0].startswith("operating_cash_flow:")
          and "2026-07-31" in gaps[0], str(gaps))
    cf_ok = _cf([stale_q1], rev_rows=[row(90, "2026-02-01", "2026-04-30", "2026-05-20", "10-Q", fp="Q1")])
    check("gaps: aligned quarters give no gap", ff.quarter_gaps(ff.extract_companyfacts(cf_ok, 1234)) == [])


# --------------------------------------------------------------------------- 2. latest / latest_guided
def test_latest():
    base = {"metric": "revenue", "unit": "USDm", "source_url": "https://e.com/x", "locator": "p1", "quote": "q"}
    rep = dict(base, value=100, period_end="2026-09-30", basis="reported")
    gui = dict(base, value=130, period_end="2027-03-31", basis="guided")
    old = dict(base, value=80, period_end="2026-06-30", basis="reported")
    lt = ff.latest([old, gui, rep])
    check("latest: reported beats a later-dated guided figure", lt["revenue"]["value"] == 100, str(lt))
    check("latest_guided: returns the guided figure", ff.latest_guided([old, gui, rep])["revenue"]["value"] == 130)
    only_g = ff.latest([gui])
    check("latest: no reported -> falls back to the latest of any basis", only_g["revenue"]["value"] == 130)
    check("latest_guided: metrics without guidance are absent", ff.latest_guided([old, rep]) == {})
    mixed = ff.latest([old, rep, dict(base, metric="ebit", value=5, period_end="2027-01-01", basis="guided")])
    check("latest: per-metric independence", mixed["revenue"]["value"] == 100 and mixed["ebit"]["value"] == 5)


# --------------------------------------------------------------------------- 3. asof
def test_asof():
    cf = _cf([row(100, "2026-02-01", "2026-04-30", "2026-05-20", "10-Q", fp="Q1")])
    for bad in ("2026-13-45", "garbage", "26-05-01"):
        try:
            ff.extract_companyfacts(cf, 1234, asof=bad)
            check(f"asof {bad!r} raises", False)
        except ValueError as e:
            check(f"asof {bad!r} raises", "asof" in str(e))
    check("asof None / '' means no filter", len(ff.extract_companyfacts(cf, 1234, asof="")) > 0
          and len(ff.extract_companyfacts(cf, 1234, asof=None)) > 0)
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "edgar_filings.py"), "facts", "NVDA", "--asof", "bogus"],
                       cwd=str(ROOT), capture_output=True, text=True, timeout=60,
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    try:
        j = json.loads(r.stdout)
    except ValueError:
        j = {}
    check("edgar facts --asof bogus: JSON error + non-zero exit, no network needed",
          r.returncode == 1 and "error" in j and "asof" in j["error"], r.stdout[:120] + r.stderr[-120:])


# --------------------------------------------------------------------------- 7. quarterly staleness
def test_quarter_staleness():
    f = md.fundamentals_staleness
    # NVDA-like: FY ends Jan; as-of mid Nov; statements stop at the quarter ending 2026-04-26 -> two quarters old
    r = f(["2026-01-25"], "2026-08-26", "2026-11-12", quarter_ends=["2026-04-26", "2026-01-25"])
    check("quarter: statements two quarters old -> stale_quarter + overall stale",
          r["stale_quarter"] is True and r["stale"] is True and r["stale_annual"] is False
          and "2026-04-26" in r["quarter_reason"] and "STALE FUNDAMENTALS" in r["banner"], str(r))
    r = f(["2026-01-25"], "2026-08-26", "2026-09-10", quarter_ends=["2026-07-26"])
    check("quarter: current quarter is fresh", r["stale_quarter"] is False and r["stale"] is False and r["banner"] is None)
    # earnings printed > 100 days after the latest quarter-end although the age is under 140
    r = f(["2026-01-25"], "2026-08-26", "2026-09-01", quarter_ends=["2026-04-26"])
    check("quarter: last-earnings date later than quarter-end + 100d -> stale",
          r["stale_quarter"] is True and "published on 2026-08-26" in r["quarter_reason"], str(r))
    r = f(["2026-01-25"], "2026-05-28", "2026-06-10", quarter_ends=["2026-04-26"])
    check("quarter: print within the reporting lag is fine", r["stale_quarter"] is False)
    r = f(["2025-12-31"], None, "2026-11-12", quarter_ends=["2026-06-30"])
    check("quarter: exactly-recent no-earnings case not stale", r["stale_quarter"] is False and r["quarter_age_days"] == 135)
    r = f(["2025-12-31"], None, "2026-11-12", quarter_ends=["2026-06-29"])
    check("quarter: 136+ days > 140 boundary respected", r["stale_quarter"] is False and r["quarter_age_days"] == 136)
    r = f(["2025-12-31"], None, "2026-11-20", quarter_ends=["2026-06-30"])
    check("quarter: 143 days old -> stale", r["stale_quarter"] is True and r["stale"] is True)
    # annual logic preserved, quarter-less call unchanged
    r = f(["2025-06-30"], None, "2026-11-12")
    check("quarter: annual-only call keeps old behaviour", r["stale"] is True and "days old" in r["reason"]
          and r["stale_quarter"] is None)
    r = f([], None, "2026-11-12")
    check("quarter: nothing known -> unknown (None)", r["stale"] is None and "unknown" in r["reason"])
    r = f([], None, "2026-11-12", quarter_ends=["2026-09-30"])
    check("quarter: no annual dates but fresh quarter -> not stale", r["stale"] is False)
    r = f(["2025-12-31"], None, "2026-11-12", quarter_ends=["junk"])
    check("quarter: unparseable quarter dates ignored", r["stale_quarter"] is None and r["stale_annual"] is False)


# --------------------------------------------------------------------------- 6. last-earnings gap
def test_last_earnings_gap():
    saved = sys.modules.get("event_calendar")

    class Boom:
        @staticmethod
        def ticker_events(*a, **k):
            raise RuntimeError("calendar down")
    sys.modules["event_calendar"] = Boom
    try:
        v, err = md._last_earnings_checked("X")
        check("last_earnings: failure is returned as a gap, not swallowed", v is None and "calendar down" in err, str(err))
        check("last_earnings: legacy wrapper still returns None", md._last_earnings("X") is None)
    finally:
        if saved is not None:
            sys.modules["event_calendar"] = saved
        else:
            sys.modules.pop("event_calendar", None)


# --------------------------------------------------------------------------- 8. recipe job
def test_edgar_facts_job():
    jobs = {j.label: j for j in pack_recipes.recipe("single-equity")}
    j = jobs.get("edgar_facts")
    check("recipe: edgar_facts job exists, optional, runs `facts`",
          j is not None and j.optional and j.argv[:2] == ("tools/edgar_filings.py", "facts"), str(j))
    check("recipe: edgar_facts writes edgar_facts.json at the run root, never sources/filing_facts.json",
          j.out == "edgar_facts.json" and "filing_facts" not in (j.out or "") and not any(
              "filing_facts" in t for t in j.argv))
    check("recipe: `edgar all` job is unchanged", "edgar" in jobs and jobs["edgar"].argv[1] == "all")


# --------------------------------------------------------------------------- 9. sector screen
def test_sector_screen():
    reg = ss.load_registry()
    no_net = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network must not be called"))
    for suf in ("SS", "NS", "SA", "SI", "TW", "V"):
        if suf in reg.get("region_by_suffix", {}):
            continue
        t = f"ZZZZ.{suf}"
        b = ss.benchmark_for(t, "Technology", reg)
        check(f".{suf}: US benchmark is only a labelled fallback", b == ("XLK", "us_sector_etf_fallback"), str(b))
        r = ss.resolve_peers(t, reg=reg, info_fn=lambda t, e: {"sector": "Technology"}, screen_fn=no_net)
        check(f".{suf}: peers payload degraded with a gap naming the suffix",
              r["status"] == "degraded" and any(f".{suf}" in g for g in (r["gaps"] or [])), str(r["gaps"]))
    idx = pd.bdate_range("2026-01-01", periods=260)
    frame = lambda t, b: (pd.DataFrame({"t": [100 + i * 0.5 for i in range(260)], "b": [100.0] * 260}, index=idx), False)
    r = ss.rs_payload("ZZZZ.SS", reg=reg, info_fn=lambda t, e: {"sector": "Technology"}, frame_fn=frame)
    check("rs: unmapped suffix -> degraded, fallback benchmark labelled",
          r["status"] == "degraded" and r["benchmark_kind"] == "us_sector_etf_fallback"
          and "fallback" in r["benchmark_note"] and any(".SS" in g for g in r["gaps"]), str(r)[:200])
    r = ss.rs_payload("NVDA", reg=reg, info_fn=lambda t, e: {"sector": "Technology"}, frame_fn=frame)
    check("rs: US line unaffected, true 12m key", r["status"] == "ok" and "12m" in r["relative_return_pct"] and r["gaps"] is None)
    short = lambda t, b: (pd.DataFrame({"t": [100 + i for i in range(150)], "b": [100.0] * 150}, index=idx[:150]), False)
    r = ss.rs_payload("NVDA", reg=reg, info_fn=lambda t, e: {"sector": "Technology"}, frame_fn=short)
    rel = r["relative_return_pct"]
    check("rs: a 150-session window is not labelled 12m", "12m" not in rel and "149d" in rel and rel["149d"] is not None, str(rel))
    check("rs: short window adds a gap and the real window length",
          r["status"] == "degraded" and any("149d" in g for g in r["gaps"]) and r["relative_return_window_sessions"] == 149)
    f251 = lambda t, b: (pd.DataFrame({"t": [100 + i for i in range(251)], "b": [100.0] * 251}, index=idx[:251]), False)
    r = ss.rs_payload("NVDA", reg=reg, info_fn=lambda t, e: {"sector": "Technology"}, frame_fn=f251)
    check("rs: a normal 1y download (251 sessions) is 12m", "12m" in r["relative_return_pct"] and r["status"] == "ok")


if __name__ == "__main__":
    test_ytd_quarters()
    test_quarter_gaps()
    test_latest()
    test_asof()
    test_quarter_staleness()
    test_last_earnings_gap()
    test_edgar_facts_job()
    test_sector_screen()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        sys.exit(1)
    print("all pit_facts tests passed")
