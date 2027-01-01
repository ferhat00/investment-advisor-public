#!/usr/bin/env python3
"""Performance desk: sync (tools/perf_store.py), statistics (perf_stats.py), dashboard, capture hook, the
perf-* agent rule and the public-mirror guard. Offline; every figure here is synthetic.

REF holds values computed once on the synthetic fixture with empyrical-reloaded 0.7.3 and QuantStats
0.0.86 in a throwaway environment; neither is a dependency. perf_stats differs from them by definition,
so without a reference here, in: ulcer index (counts the base point), skew and kurtosis (population moments).

The JavaScript engine is compared with the Python one through Node. Without Node that check is skipped,
or fails when REQUIRE_NODE is set (CI).
"""
import contextlib
import csv
import datetime as dt
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from decimal import DecimalException
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in ("tools", "scripts", os.path.join("scripts", "hooks")):
    sys.path.insert(0, os.path.join(ROOT, p))
import broker_capture  # noqa: E402
import perf_dashboard  # noqa: E402
import perf_stats as st  # noqa: E402
import perf_store as ps  # noqa: E402
import portfolio_context as pc  # noqa: E402
import portfolio_perf as cli  # noqa: E402
import seat_read_guard  # noqa: E402
import seat_write_guard  # noqa: E402
import sync_public  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures", "portfolio_perf")
FAILURES = []
REF = {"return": 0.0611620956, "vol": 0.2043037644, "sharpe": 0.0548291815, "sortino": 0.0770266417,
       "max_drawdown": -0.1602954567, "downside_dev": 0.1454391710, "beta": 1.1310675307, "omega": 1.0083233403,
       "tracking_error": 0.1322669848, "var95": 0.0211448786, "cvar95": 0.0249157767, "information_ratio": -0.2485586988}


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def near(a, b, tol=1e-9):
    return a is not None and b is not None and abs(a - b) <= tol


def fill(tid, day, side="BUY", size=10.0, price=100.0, net=None, pnl=0.0, sym="AAA", ccy="GBP", order=None, sec="STK", fee=1.0):
    return {"trade_id": tid, "trade_time": f"{day}T10:00:00Z", "order_id": order or "O" + tid, "symbol": sym, "company_name": sym,
            "sec_type": sec, "side": side, "size": size, "price": price, "net_amount": size * price if net is None else net,
            "commission": fee, "realized_pnl": pnl, "currency": ccy, "exchange": "TEST", "order_type": "LIMIT"}


def perf(points, start=None):
    """points: [(YYYYMMDD, nav, cumulative return)] -> a response shaped like get_pa_performance_all_periods."""
    p = {"dates": [x[0] for x in points], "nav": [x[1] for x in points], "cps": [x[2] for x in points], "frequency": "D"}
    if start:
        p.update(start_date=start[0], start_nav=start[1])
    return {"portfolio_measure": "TWR", "accounts": {"account": {"base_currency": "GBP", "periods": {"1Y": p}}}}


def cap(kind, data, utc, **inp):
    return {"kind": kind, "input": inp, "utc": utc, "data": data, "path": None}


def fx(ccy, day):
    return {"GBP": 1.0, "USD": 0.8}.get(ccy)


def quiet_bench(dates, errs=None):
    df = pd.DataFrame({"date": list(dates)})
    for c in ps.NUMERIC["benchmarks"]:
        df[c] = 100.0
    return df


def do_sync(d, caps, now):
    return ps.sync(caps, data_dir=d, ref=None, fx=fx, themes={"AAA": "ai"}, bench_fn=quiet_bench, now=now)


def test_sync(tmp):
    d = os.path.join(tmp, "store")
    f = [fill("1", "2026-03-02"), fill("2", "2026-03-03", "SELL", 5, 110, pnl=48.0),
         fill("3", "2026-03-03", size=100, price=250.0, net=250.0, sym="PEN"),         # pence quote, pounds value
         fill("4", "2026-03-03", size=1000, price=0.8, ccy="USD", sym="GBP.USD", sec="CASH")]
    p1 = perf([("20260302", 1000.0, 0.0), ("20260303", 1010.0, 0.01), ("20260304", 1530.2, 0.0302)], ("20260227", 1000.0))
    r = do_sync(d, [cap("trades", {"trades": f[:3]}, "2026-03-04T18:00:00Z", period="DAYS_7"),
                    cap("trades", {"trades": f[1:]}, "2026-03-04T18:00:01Z", period="DAYS_7"),
                    cap("performance", p1, "2026-03-04T18:00:02Z")], "2026-03-04T18:01:00Z")
    t, nav = ps.read("trades", d), ps.read("nav", d)
    check("overlapping pulls add each fill once", r["entry"]["trades_added"] == 4 and len(t) == 4, str(r["entry"]))
    check("pence-quoted fill is valued from net_amount", near(t.loc[t.symbol == "PEN", "net_gbp"].iloc[0], 250.0)
          and near(t.loc[t.symbol == "PEN", "unit_price"].iloc[0], 2.5))
    check("foreign fill is converted at the trade-date rate", near(t.loc[t.symbol == "GBP.USD", "net_gbp"].iloc[0], 640.0))
    want = 1530.2 - 1010.0 * (1.0302 / 1.01)
    check("a deposit is inferred from NAV against return", near(nav.iloc[-1]["flow_gbp"], round(want, 2)) and want > 499
          and (nav["flow_gbp"].iloc[:-1] == 0).all(), nav.to_string())
    check("today's NAV is provisional, earlier days are not", nav["provisional"].tolist() == [0, 0, 0, 1], nav.to_string())
    before = {n: open(ps.path_of(n, d), "rb").read() for n in ("trades", "nav")}
    r = do_sync(d, [cap("trades", {"trades": f}, "2026-03-04T19:00:00Z", period="DAYS_7"),
                    cap("performance", p1, "2026-03-04T19:00:00Z")], "2026-03-04T19:01:00Z")
    check("a second run adds nothing and leaves both files byte-identical", r["entry"]["trades_added"] == 0
          and r["entry"]["nav_days_added"] == 0 and all(open(ps.path_of(n, d), "rb").read() == b for n, b in before.items()))
    p2 = perf([("20260304", 1520.0, 0.0), ("20260305", 1535.2, 0.01)])
    r = do_sync(d, [cap("performance", p2, "2026-03-06T08:00:00Z")], "2026-03-06T08:01:00Z")
    nav = ps.read("nav", d).set_index("date")
    check("a provisional day is replaced by the settled figure", nav.at["2026-03-04", "nav_gbp"] == 1520.0
          and nav.at["2026-03-04", "provisional"] == 0 and r["entry"]["nav_days_revised"] == 1, nav.to_string())
    check("settling a provisional day is not reported as a restatement", not r["warnings"], str(r["warnings"]))
    check("the store passes its own check", ps.check(d) == [], str(ps.check(d)))
    r = do_sync(d, [cap("trades", {"trades": [fill("9", "2026-06-01")]}, "2026-06-03T08:00:00Z", period="DAYS_7")], "2026-06-03T08:01:00Z")
    check("a hole in the trade history is reported", any("gap are missing" in w for w in r["warnings"]), str(r["warnings"]))

    check("and the covered date stays put, so the gap is asked for again", r["entry"]["trades_covered_to"] < "2026-03-06",
          str(r["entry"]))
    r = do_sync(d, [cap("trades", {"trades": []}, "2027-09-03T08:00:00Z", period="DAYS_7")], "2027-09-03T08:01:00Z")
    check("a gap IBKR can no longer supply does not block the covered date", r["entry"]["trades_covered_to"] == "2027-09-03"
          and r["warnings"], str(r["entry"]))

    today = dt.date(2026, 12, 20)
    check("need: recent history asks for one short window", ps.plan_periods(dt.date(2026, 12, 18), today) == (["DAYS_7"], None))
    per, gap = ps.plan_periods(None, today)
    check("need: an empty store asks for everything IBKR has", per[0] == "YEAR_TO_DATE" and "FOUR_QUARTERS_AGO" in per and gap is None, str(per))
    _, gap = ps.plan_periods(dt.date(2025, 3, 1), today)
    check("need: history IBKR no longer holds is reported as a gap", gap == (dt.date(2025, 3, 2), dt.date(2025, 9, 30)), str(gap))

    with open(ps.path_of("nav", d), "a", encoding="utf-8") as fh:
        fh.write(open(ps.path_of("nav", d), encoding="utf-8").read().splitlines()[-1] + "\n")
    check("check finds a duplicated row", any("duplicate" in x for x in ps.check(d)))
    cols, rows = ps.query("select count(*) n from trades", d)
    check("sql reads the CSVs", cols == ["n"] and rows == [(5,)], str(rows))
    for bad in ("delete from trades", "with x as (select 1) delete from trades"):
        try:
            ps.query(bad, d)
            check(f"sql refuses: {bad}", False)
        except Exception:  # noqa: BLE001 - either our error or SQLite's read-only one
            check(f"sql refuses: {bad}", True)


def test_transfer_tax(tmp):
    """UK stamp duty reserve tax, Hong Kong stamp duty and the French, Italian and Spanish financial transaction
    taxes are recorded per fill, since the broker's fills carry commission but no tax field (sources: the ledger's
    broker check found UK and Hong Kong buys short by exactly the duty; the ask to record the French, Italian and
    Spanish taxes, which the broker charges apart from the trade). Names copy the shapes the broker gives; the
    companies are invented."""
    costs = ps.load_config_json("costs.json")
    uk, eu = costs["stamp_duty"]["rate"], {k: costs["transaction_tax"]["by_suffix"][k]["rate"] for k in ("PA", "MI", "MC")}

    def f(tid, name, ccy="GBP", side="BUY", net=2000.0, exch="LSE", sec="STK"):
        return dict(fill(tid, "2026-03-02", side, net=net, sym="S" + tid, ccy=ccy, sec=sec), company_name=name, exchange=exch)
    fills = [f("1", "EXAMPLE HOLDINGS PLC"),                                   # a UK plc bought: taxed
             f("2", "EXAMPLE HOLDINGS PLC", side="SELL"),                     # UK duty falls on the buyer only
             f("3", "ISHARES EXAMPLE GILTS 0-5YR UCITS", exch="EUDARK"),      # an ETF filled on a dark venue
             f("4", "EXAMPLE PHYSICAL GOLD", exch="LSEETF"),                  # filled on an ETF venue
             f("5", "EXAMPLE AIRLINES-DI", exch="EUDARK"),                    # depositary interest in a foreign company
             f("6", "EXAMPLE METALS LTD", exch="TRQXUK"),                     # incorporated outside the UK
             f("7", "EXAMPLE TECH-CLASS B", ccy="HKD", net=20000.0, exch="SEHK"),
             f("8", "EXAMPLE TECH-CLASS B", ccy="HKD", side="SELL", net=20000.5, exch="SEHK"),
             f("9", "EXAMPLE HANG SENG INDEX ETF", ccy="HKD", net=20000.0, exch="SEHK"),
             f("10", "EXAMPLE CORP", ccy="USD", exch="NASDAQ"),
             f("11", "British pound", ccy="USD", exch="FXCONV", sec="CASH"),
             f("12", "EXAMPLE ELECTRIC SE", ccy="EUR", exch="SBF"),                  # a French company bought in Paris
             f("13", "EXAMPLE ELECTRIC SE", ccy="EUR", side="SELL", exch="SBF"),     # the tax falls on the buyer only
             f("14", "EXAMPLE BANCA SPA", ccy="EUR", exch="BVME"),
             f("15", "ISHARES EXAMPLE EM LCL GOV BND", ccy="EUR", exch="BVME"),     # an ETF filled in Milan
             f("16", "EXAMPLE ENERGIA SA", ccy="EUR", exch="BM"),
             f("17", "EXAMPLE SEMICONDUCTOR NV", ccy="EUR", exch="SBF"),            # a Dutch company listed in Paris
             f("18", "EXAMPLE MOTOREN SE", ccy="EUR", exch="IBIS")]                 # Germany has no such tax
    d = os.path.join(tmp, "taxed")
    do_sync(d, [cap("trades", {"trades": fills}, "2026-03-04T18:00:00Z", period="DAYS_7")], "2026-03-04T18:01:00Z")
    got = ps.read("trades", d).set_index("trade_id")["transfer_tax"].to_dict()
    # Hong Kong at 0.1%: HKD 20 exactly on 20000; 20.0005 on 20000.5, and a part of HKD 1 counts as a whole one
    want = {"1": uk * 2000, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0, "6": 0.0, "7": 20.0, "8": 21.0, "9": 0.0,
            "10": 0.0, "11": 0.0}
    check("transfer tax: UK plc buys and both Hong Kong sides, nothing on funds, foreign issuers or other venues",
          all(near(got[k], v) for k, v in want.items()), str(got))
    want_eu = {"12": eu["PA"] * 2000, "13": 0.0, "14": eu["MI"] * 2000, "15": 0.0, "16": eu["MC"] * 2000, "17": 0.0,
               "18": 0.0}
    check("transfer tax: French, Italian and Spanish shares bought, nothing on a sale, a fund, a Dutch company or a "
          "German line", all(near(got[k], v) for k, v in want_eu.items()), str(got))
    want.update(want_eu)

    old = os.path.join(tmp, "legacy")
    os.makedirs(old)
    shutil.copy(ps.path_of("trades", d), ps.path_of("trades", old))
    legacy = pd.read_csv(ps.path_of("trades", old), dtype=str, keep_default_na=False).drop(columns=["transfer_tax"])
    legacy.to_csv(ps.path_of("trades", old), index=False)
    check("a trades.csv without transfer_tax still reads, the column blank", ps.read("trades", old)["transfer_tax"].isna().all())
    do_sync(old, [cap("trades", {"trades": []}, "2026-03-05T18:00:00Z", period="DAYS_7")], "2026-03-05T18:01:00Z")
    back = ps.read("trades", old).set_index("trade_id")["transfer_tax"].to_dict()
    check("the next sync records the tax on the stored fills", all(near(back[k], v) for k, v in want.items()), str(back))


def test_run_history(tmp):
    """A committee run's live pull adds its new fills; anything else leaves the history alone."""
    d, p = os.path.join(tmp, "hist2"), os.path.join(tmp, "trade_history.json")

    def save(*fills):
        with open(p, "w", encoding="utf-8") as fh:
            json.dump({"trades": list(fills)}, fh)
        return [p]
    kw = {"ref": None, "fx": fx, "themes": {}}
    check("no history in the checkout: nothing is created", ps.add_trades(save(fill("1", "2026-03-02")), d, **kw)["status"] == "skipped"
          and not os.path.exists(d))
    do_sync(d, [cap("trades", {"trades": [fill("1", "2026-03-02")]}, "2026-03-04T18:00:00Z", period="DAYS_7"),
                cap("performance", perf([("20260302", 1000.0, 0.0), ("20260303", 1010.0, 0.01)]), "2026-03-04T18:00:00Z")],
            "2026-03-04T18:01:00Z")

    def files():
        return {n: open(ps.path_of(n, d), "rb").read() for n in ps.SCHEMAS}
    before = files()
    r = ps.add_trades(save(fill("1", "2026-03-02")), d, **kw)
    check("a run with no new trades leaves every file untouched", r["new_fills"] == 0 and files() == before, str(r))
    r = ps.add_trades(save(fill("1", "2026-03-02"), fill("2", "2026-03-04", "SELL", pnl=5.0)), d, now="2026-03-05T09:00:00Z", **kw)
    after = files()
    check("a run adds only its new trades", r["new_fills"] == 1 and len(ps.read("trades", d)) == 2 and ps.check(d) == [], str(r))
    check("and leaves NAV, holdings, benchmarks and statistics alone", all(after[n] == before[n] for n in (
        "nav", "positions", "benchmarks", "stats_history")))
    calls, real = [], ps.add_trades
    ps.add_trades = lambda paths: calls.append(paths) or {"status": "ok"}
    run = os.path.join(ROOT, "theses", "2099-01-01-TEST")
    try:
        ok = [pc.update_history(*a, ROOT)["status"] for a in ((run, [p], True), (run, [p], False), (run, None, True), (tmp, [p], True))]
        ps.add_trades = lambda paths: 1 / 0
        broken = pc.update_history(run, [p], True, ROOT)["status"]
    finally:
        ps.add_trades = real
    check("only a live pull for a run under theses/ updates the history", ok == ["ok", "skipped", "skipped", "skipped"]
          and len(calls) == 1, str(ok))
    check("a history problem never stops the run", broken == "failed", broken)


def test_trading():
    th = {"AAA": "ai"}
    rows = [fill("1", "2026-01-05", size=10, price=10, order="A"), fill("2", "2026-01-05", size=10, price=10, order="A"),
            fill("3", "2026-01-15", "SELL", 20, 15, pnl=98.0, order="B"),      # win, held 10 days
            fill("4", "2026-02-01", size=10, price=20, order="C"),
            fill("5", "2026-02-02", "SELL", 10, 15, pnl=-52.0, order="D"),     # loss, held 1 day
            fill("6", "2026-02-05", size=10, price=14, order="E"),             # bought back 3 days later
            fill("7", "2026-02-10", "SELL", 5, 30, pnl=20.0, sym="OLD", order="F")]     # opened before the history
    df = ps.trade_rows(rows, fx, th, "2026-03-01T00:00:00Z")
    o = st.orders(df)
    t = st.trading(o, "2026-01-01", "2026-03-01", 1000.0)
    check("fills are grouped into orders", t["orders"] == 6 and t["closes"] == 3, str(t["orders"]))
    check("win rate, profit factor, expectancy by hand", near(t["win_rate"], 2 / 3) and near(t["profit_factor"], 118 / 52)
          and near(t["expectancy_gbp"], 66 / 3) and near(t["payoff"], 59 / 52), str(t))
    check("holding days are first in, first out", near(t["median_hold_win"], 10) and near(t["median_hold_loss"], 1), str(t))
    check("a position opened before the history has an unknown holding period", t["hold_unknown"] == 1
          and next(x for x in o if x["symbol"] == "OLD")["hold_days"] is None)
    check("a re-buy within 7 days of a loss is counted", t["rebuys_after_loss"] == 1, str(t["rebuys_after_loss"]))
    lo, hi = st.wilson(5, 10)
    check("Wilson interval for 5 of 10", near(lo, 0.2366, 1e-4) and near(hi, 0.7634, 1e-4), f"{lo} {hi}")


def test_average_cost(tmp):
    """A sell the broker priced at the average cost of the shares held counts at the loss on its oldest shares, except
    where the open position still carries that average (source: the ask to use the oldest-lot loss in the trading
    statistics, after the decision ledger found one such sell). In the fixture each of EEE, FFF and GGG buys 2 at 100,
    then 2 at 40, and sells 2 at 50, with commission of 1 a fill:
      EEE  GBP, stamp duty 2 and 1 in the broker's cost: shares cost 203/2 = 101.5 and 82/2 = 41, sold for 99/2 = 49.5.
           Oldest: 2 * (49.5 - 101.5) = -104. The broker says 2 * (49.5 - 71.25) = -43.5.
      FFF  USD at 0.8, position still at the average of 70.5: the broker's -42 stands, -33.60 in pounds.
      GGG  EUR at 0.85, sold in two fills for 49 a share after commission, its French tax outside the broker's cost:
           2 * (49 - 100.5) = -103, or -87.55 in pounds. The broker says 2 * (49 - 70.5) = -43."""
    d = os.path.join(tmp, "average")
    shutil.copytree(FIX, d)
    want = {"EEE": -104.0, "FFF": -33.6, "GGG": -87.55}

    def agrees(name, got):
        check(name, all(near(got[s], v) for s, v in want.items()), str(got))

    def by_symbol(trading):
        return {s: trading["by_symbol"][s]["pnl_gbp"] for s in want}
    agrees("average-cost sells count at the oldest-lot loss in the statistics",
           by_symbol(cli.compute(d, True, [], save_history=False)["windows"]["1M"]["trading"]))
    out, argv = io.StringIO(), sys.argv
    sys.argv = ["portfolio_perf.py", "stats", "--from", "2025-06-01", "--to", "2025-06-27", "--data-dir", d]
    try:
        with contextlib.redirect_stdout(out):
            cli.main()
    finally:
        sys.argv = argv
    agrees("and in a dated period", by_symbol(json.loads(out.getvalue())["trading"]))
    store = {n: ps.read(n, d) for n in ps.SCHEMAS}
    sold = store["trades"][store["trades"]["order_id"].isin(["AVGEEE", "AVGFFF", "AVGGGG"])]
    agrees("and in the list of new orders, whose buys are older",
           {o["symbol"]: o["pnl_gbp"] for o in cli.new_trades(sold, store)})
    half = store["trades"][store["trades"]["trade_id"] != "T00303"]     # EEE's first buy is not in the history
    kept = {o["symbol"]: o["pnl_gbp"] for o in st.orders(st.on_oldest_lots(half, store["positions"])) if o["side"] == "SELL"}
    check("without the oldest buy the broker's figure stands", near(kept["EEE"], -43.5), str(kept["EEE"]))


def test_statistics():
    nav, bench = ps.read("nav", FIX), ps.read("benchmarks", FIX)
    c = st.core(nav, bench, "2024-01-01", "2025-06-27")
    for k, v in REF.items():
        check(f"{k} equals the library value", near(c[k], v, 1e-9), f"{c[k]} vs {v}")
    check("drawdown path by hand", np.allclose(st.drawdown_path([1, 2, 1, 3, 1.5]), [0, 0, -.5, 0, -.5]))
    check("XIRR: 100 becomes 110 in 365 days is 10%", near(st.xirr([("2025-01-01", -100), ("2026-01-01", 110)]), 0.10, 1e-6))
    check("monthly returns chain to the total", near(math.prod(1 + x for x in st.monthly(
        nav["date"].tolist(), nav["twr_index"].tolist()).values()) - 1, nav["twr_index"].iloc[-1] - 1, 1e-9))
    y = st.core(nav, bench, "2025-01-01", "2025-06-29")
    check("a period under a year is not annualised", y["cagr"] is None and y["calmar"] is None)
    w = st.core(nav, bench, "2024-01-01", "2025-06-29")
    check("a weekend mark moves the return but not the volatility", near(w["vol"], c["vol"]) and not near(w["return"], c["return"]))
    b = st.core(nav, bench, "2025-01-01", "2025-06-29")
    check("a window starts from the close before its first day", b["base_date"] == "2024-12-31", b["base_date"])
    # 31 January minus a month, and leap years
    check("window starts on short months", st.window_start("2025-03-31", "1M", "x") == "2025-02-28"
          and st.window_start("2024-03-31", "1M", "x") == "2024-02-29" and st.window_start("2025-12-31", "1M", "x") == "2025-11-30")


def test_risk_contribution():
    """Intent: the shares of the book's risk use real returns only and name the holdings that lack days.
    80 weekday closes, weights A 0.5 and B 0.3. On four days A falls 2% and B 4%: R = -0.010 - 0.012 = -0.022.
    On day 40 A falls 20% and B has no close (its exchange is shut). Common days: 79 returns less that one = 78,
    so 4 tail days, the four shared losses, and B's share is 0.012 / 0.022 = 54.55%. A carried-forward close
    would make day 40 a tail day with B at 0 and give B 21.69%.
    Volatility keeps A's fall, as a move over two days: 79 common closes give 78 moves over 79 weekdays, four of
    R = -0.022 and one of -0.10. Squares of R: 4 x 0.022^2 + 0.10^2 = 0.011936, less 0.188^2 / 78 = 0.00045313, is
    0.01148287. B with R: 4 x 0.04 x 0.022 = 0.00352, less 0.16 x 0.188 / 78 = 0.00038564, is 0.00313436. B's
    share: 0.3 x 0.00313436 / 0.01148287 = 8.19%. A year of 260 days holds 260 x 78 / 79 = 256.71 moves, so the
    book's volatility is sqrt(256.71 x 0.01148287 / 78) = 19.44%. Without the fall B would have 54.55% here too."""
    idx = pd.bdate_range("2026-01-05", periods=80)
    a, b = np.zeros(80), np.zeros(80)
    for i in (10, 25, 55, 70):
        a[i], b[i] = -0.02, -0.04
    a[40] = -0.20
    close = {"A": pd.Series(100 * np.cumprod(1 + a), index=idx), "B": pd.Series(50 * np.cumprod(1 + b), index=idx).drop(idx[40])}
    pos = pd.DataFrame({"symbol": ["A", "B"], "yahoo": ["A", "B"], "currency": "GBP", "price": 1.0, "asset_class": "equity"})
    import portfolio_opt
    with mock.patch.object(portfolio_opt, "_resolve", lambda r, period, gaps: (r["ticker"], close[r["ticker"]], 1.0)), \
            mock.patch.object(portfolio_opt, "to_base_prices", lambda px, *_, **__: px):
        rc = st.risk_contribution(st.holding_prices(pos, []), {"A": 0.5, "B": 0.3})
    es, vol = ({r["symbol"]: r[k] for r in rc["rows"]} for k in ("es_share", "vol_share"))
    check("worst-day shares leave out a day one holding has no close", near(es["B"], 0.012 / 0.022) and near(es["A"], 0.010 / 0.022),
          str(es))
    check("volatility shares keep the move over a day one holding has no close", near(vol["B"], 0.0819, 5e-5)
          and near(vol["A"], 0.9181, 5e-5), str(vol))
    check("the book's yearly volatility allows for the move over two days", near(rc["book_vol"], 0.1944, 5e-5),
          str(rc["book_vol"]))
    check("the day count is the days every holding has a return", rc["days"] == 78, str(rc["days"]))
    check("the holding that lacks a day is named", rc["window"]["short_history"] == [
        {"ticker": "B", "weight_pct_nav": 30.0, "days_covered": 78, "days_missing": 1, "first_date": "2026-01-06",
         "last_date": "2026-04-24"}], str(rc["window"]["short_history"]))


def test_history(tmp):
    d = os.path.join(tmp, "hist")
    shutil.copytree(FIX, d)
    cli.compute(d, True, [], save_history=True)
    n = len(ps.read("stats_history", d))
    cli.compute(d, True, [], save_history=True)
    h = ps.read("stats_history", d)
    check("a same-day rerun replaces that day's statistics", n > 50 and len(h) == n and not h.duplicated(ps.KEYS["stats_history"]).any(),
          f"{n} -> {len(h)}")
    check("each row carries the calculation version", set(h["calc_version"].astype(str)) == {st.CALC_VERSION})


def test_dashboard(tmp):
    d = os.path.join(tmp, "dash")
    shutil.copytree(FIX, d)
    stats = cli.compute(d, True, [], save_history=True)
    page = open(perf_dashboard.build(stats, d, os.path.join(tmp, "d.html")), encoding="utf-8").read()
    check("no network access: policy blocks every connection", "default-src 'none'" in page and "connect-src 'none'" in page
          and "unsafe-eval" not in page)
    shell = open(os.path.join(ROOT, "tools", "perf_dashboard_template.html"), encoding="utf-8").read()
    check("the page loads nothing external", not re.search(r"(?:src|href)\s*=\s*[\"'](?:https?:)?//|@import|\bfetch\(", shell))
    check("the page never writes HTML from data", not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", shell))
    blob = re.search(r'<script type="application/json" id="embedded">(.*?)</script>', page, re.S).group(1)
    check("markup in a company name cannot leave the data block", "<" not in blob and "<Corp> & Co" in json.loads(blob)["files"]["trades"])
    check("embedded files equal the CSVs", json.loads(blob)["files"]["nav"] == open(ps.path_of("nav", d), encoding="utf-8").read())
    empty = perf_dashboard.render()
    check("the empty page embeds no data", re.search(r'id="embedded">null</script>', empty) is not None)
    if os.path.isdir(os.path.dirname(perf_dashboard.PAGE)):         # absent in the public mirror
        try:
            with open(perf_dashboard.PAGE, encoding="utf-8") as fh:
                committed = fh.read()
        except OSError:
            committed = ""
        head, tail = perf_dashboard.render(plotly="@@").split("@@")     # any Plotly version is fine; the rest must match
        check("the committed Load data page is current and holds no data (else run: portfolio_perf.py dashboard --empty)",
              committed.startswith(head) and committed.endswith(tail))


def expected():
    s = {n: ps.read(n, FIX) for n in ("nav", "benchmarks", "trades", "positions")}
    ords, cases, end = st.orders(st.on_oldest_lots(s["trades"], s["positions"])), [], s["nav"].iloc[-1]["date"]
    for a, b, k in (("2024-01-01", end, "spy_gbp"), ("2024-01-01", "2025-06-27", "vwrp"), ("2025-01-01", end, "qqq_gbp"),
                    ("2025-05-29", end, "mix_60_40"), ("2024-03-03", "2024-09-15", "spy_gbp")):
        c, x = st.core(s["nav"], s["benchmarks"], a, b, k), st.series(s["nav"], s["benchmarks"], a, b, k)
        cases.append({"start": a, "end": b, "key": k, "core": c, "trading": st.trading(ords, a, b, c.get("avg_nav_gbp")),
                      "rolling": st.rolling(s["nav"], s["benchmarks"], a, b, k), "monthly": st.monthly(x["dates"], x["levels"])})
    ends = ("2025-06-29", "2025-03-31", "2024-02-29", "2025-12-31")
    r = list(np.random.default_rng(1).normal(0, .01, 100))
    return perf_dashboard._clean({"cases": cases, "cone_input": r, "cone": st.cone(r, 20), "version": st.CALC_VERSION,
                                  "window_starts": [[e, w, st.window_start(e, w, "2024-01-01")] for e in ends
                                                    for w in (*st.WINDOWS, "6M")]})


def test_parity(tmp):
    node = shutil.which("node")
    if not node:
        check("Python and JavaScript agree (Node)", not os.environ.get("REQUIRE_NODE"), "REQUIRE_NODE is set but node is not on PATH")
        print("      skipped: Node is not installed here; CI runs it")
        return
    p = os.path.join(tmp, "expected.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(expected(), fh)
    r = subprocess.run([node, os.path.join(ROOT, "tests", "perf_parity.js"), p], capture_output=True, text=True, timeout=120)
    check("Python and JavaScript agree (Node)", r.returncode == 0, (r.stderr or r.stdout)[:600])


def test_capture(tmp):
    box = os.path.join(tmp, "box")
    big = json.dumps({"trades": [fill(str(i), "2026-03-02") for i in range(3000)]})
    tool = "mcp__0000__get_account_trades"
    for resp in (big, [{"type": "text", "text": big}], {"content": [{"type": "text", "text": big}]}):
        path = broker_capture.capture({"tool_name": tool, "tool_input": {"period": "DAYS_7"}, "tool_response": resp}, box)
        caps, bad = ps.load_inbox(box)
        check(f"captured in full ({type(resp).__name__} response)", not bad and len(caps[0]["data"]["trades"]) == 3000
              and caps[0]["input"] == {"period": "DAYS_7"}, str(bad))
        check("capture file is private to the user", os.name == "nt" or os.stat(path).st_mode & 0o077 == 0)
        os.remove(path)
    for name, resp in (("mcp__0000__create_order_instruction", "x"), ("mcp__0000__get_price_history", "x"), ("Bash", "x"),
                       (tool, {"isError": True, "content": []}), (tool, None)):
        check(f"not captured: {name} {str(resp)[:20]}", broker_capture.capture({"tool_name": name, "tool_response": resp}, box) is None)
    broker_capture.capture({"tool_name": tool, "tool_response": big[:5000]}, box)
    caps, bad = ps.load_inbox(box)
    check("a shortened response is reported, not used", not caps and len(bad) == 1, str(bad))
    wt = os.path.join(tmp, "wt")
    os.makedirs(os.path.join(wt, "config"))
    os.makedirs(os.path.join(wt, "theses", "x"))
    open(os.path.join(wt, "config", "ibkr_allowlist.json"), "w").close()
    check("the inbox belongs to the checkout the session works in",
          broker_capture.inbox_for(os.path.join(wt, "theses", "x")) == os.path.join(wt, ".claude", "state", "broker_inbox")
          and broker_capture.inbox_for(None).startswith(ROOT))
    with open(os.path.join(ROOT, ".claude", "settings.json"), encoding="utf-8") as fh:
        post = json.load(fh)["hooks"]["PostToolUse"]
    rx = [e["matcher"] for e in post if any("broker_capture.py" in h["command"] for h in e["hooks"])]
    allow = json.load(open(os.path.join(ROOT, "config", "ibkr_allowlist.json"), encoding="utf-8"))
    check("the hook is wired to exactly its tools", len(rx) == 1 and {t for t in allow["allowed"] + allow["forbidden"]
          if re.fullmatch(rx[0], "mcp__0000__" + t)} == broker_capture.TOOLS == set(ps.TOOLS) and broker_capture.TOOLS <= set(allow["allowed"]))


def test_transcript(tmp):
    p = os.path.join(tmp, "s.jsonl")
    body = json.dumps({"trades": [fill("1", "2026-03-02")]})
    rows = [{"message": {"content": [{"type": "tool_use", "id": "a", "name": "mcp__0__get_account_trades", "input": {"period": "DAYS_7"}},
                                     {"type": "tool_use", "id": "b", "name": "Bash", "input": {}}]}},
            {"timestamp": "2026-03-04T18:00:00.123Z", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "a", "content": [{"type": "text", "text": body}]},
                {"type": "tool_result", "tool_use_id": "b", "content": body}]}}]
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
    caps, bad = ps.load_transcript(p)
    check("transcript fallback reads broker results only", len(caps) == 1 and not bad and caps[0]["utc"] == "2026-03-04T18:00:00Z"
          and caps[0]["input"] == {"period": "DAYS_7"}, str(caps)[:200])


def test_perf_agents():
    names = {f[:-3] for f in os.listdir(os.path.join(ROOT, ".claude", "agents")) if f.startswith("perf-")}
    check("the two review agents exist and are not seats", names == {"perf-analyst", "perf-trade-coach"}
          and not names & seat_write_guard.committee() and not names & seat_read_guard.committee(), str(names))
    for n in names:
        head = open(os.path.join(ROOT, ".claude", "agents", n + ".md"), encoding="utf-8").read().split("---")[1]
        check(f"{n} has no broker, web or edit tool", re.search(r"^tools: Read, Grep, Glob, Bash, Write$", head, re.M) is not None
              and f"name: {n}\n" in head)

    def blocked(agent, path):
        return seat_write_guard.decide({"tool_name": "Write", "agent_type": agent, "tool_input": {"file_path": path}, "cwd": "/repo"},
                                       seat_write_guard.committee())[0]
    check("a review agent writes its own review", not blocked("perf-analyst", "portfolio_data/reviews/2026-03-01/perf-analyst.md"))
    check("and nothing else", all(blocked("perf-analyst", p) for p in (
        "portfolio_data/reviews/2026-03-01/perf-trade-coach.md", "portfolio_data/trades.csv", "tools/x.py",
        "theses/2026-12-11-TEST/scratch/x.md", "portfolio_data/reviews/2026-03-01/../../trades.csv")))
    ctx = seat_read_guard.Ctx("quality", "2026-12-11-TEST")
    check("a round-1 seat cannot read the desk's files",
          all(seat_read_guard.file_problem(p, ctx) for p in ("portfolio_data/trades.csv", "build/portfolio/stats.json",
                                                             ".claude/state/broker_inbox/x.json"))
          and seat_read_guard.bash_problem("head portfolio_data/nav.csv", ctx) and seat_read_guard.grep_problem({"path": "portfolio_data"}, ctx)
          and not seat_read_guard.file_problem("tools/portfolio_perf.py", ctx) and not seat_read_guard.bash_problem("cat tools/perf_stats.py", ctx))


def test_mirror(tmp):
    stage = os.path.join(tmp, "stage")
    names = {}
    for n in ("trades", "nav", "positions", "stats_history", "sync_log"):
        names[f"notes/{n}_copy.csv"] = ",".join(ps.SCHEMAS[n]) + "\n"
    fixture = "tests/fixtures/portfolio_perf/nav.csv"
    for rel, text in {**names, fixture: ",".join(ps.SCHEMAS["nav"]) + "\n", "portfolio_data/reviews/x.md": "x\n",
                      "config/ok.csv": "date,value\n"}.items():
        os.makedirs(os.path.dirname(os.path.join(stage, rel)), exist_ok=True)
        with open(os.path.join(stage, rel), "w", encoding="utf-8") as fh:
            fh.write(text)
    check("portfolio_data/ is excluded from the public copy", all(sync_public.is_excluded("portfolio_data/" + x) for x in (
        "trades.csv", "nav.csv", "reviews/2026-03-01/perf-analyst.md")) and not sync_public.is_excluded("tools/perf_store.py"))
    hits = sync_public.scan_account_data(stage, [*names, fixture, "portfolio_data/reviews/x.md", "config/ok.csv"])
    check("a copy of an account file anywhere stops the sync; the synthetic fixture does not",
          set(hits) == {*names, "portfolio_data/reviews/x.md"}, str(hits))
    files = [f for f in sync_public.tracked_files() if not sync_public.is_excluded(f) and os.path.isfile(os.path.join(ROOT, f))]
    check("nothing tracked today would stop the sync", sync_public.scan_account_data(ROOT, files) == [],
          str(sync_public.scan_account_data(ROOT, files))[:300])
    blocked = ("audits/x.csv", "stats.csv", "config/foo.xlsx", "build/portfolio/stats.parquet", "notes/nav.TSV")
    allowed = ("tests/fixtures/portfolio_perf/nav.csv", "tests/fixtures/edgar/yahoo_form4_style.csv",
               "theses/NVDA-smoketest/prices.csv")
    check("every tabular file outside the fixture allowlist stays out of the public copy",
          all(sync_public.is_excluded(p) for p in blocked) and not any(sync_public.is_excluded(p) for p in allowed))
    check("a staged tabular file outside the allowlist stops the sync",
          sync_public.scan_tabular([*blocked, *allowed, "tools/perf_store.py"]) == list(blocked))
    check("nothing tracked today is a blocked tabular file in the public copy", sync_public.scan_tabular(files) == [])
    pub = sync_public.stage(["tools/perf_store.py"])
    try:
        with open(os.path.join(pub, ".gitignore"), encoding="utf-8") as fh:
            ignore = fh.read().splitlines()
    finally:
        shutil.rmtree(pub, ignore_errors=True)
    check("the owner's name/email list is kept out of the public copy",
          sync_public.is_excluded("config/private_strings.json"))
    if os.path.isdir(os.path.join(ROOT, "portfolio_data")):
        check("the private repository loads the owner's name/email list", bool(sync_public.FORBIDDEN_STRINGS))
    else:
        print("skip  the owner's name/email list  (not in the public mirror)")
    check("the public snapshot ignores CSVs and portfolio_data/", {"*.csv", "portfolio_data/"} <= set(ignore), str(ignore))


def dry_run(tmp, history, test_line):
    """(exit code, output) of the public sync on a repo whose one published test holds test_line."""
    repo = tempfile.mkdtemp(dir=tmp)
    for rel, text in {".gitignore": "", "tests/test_x.py": "# a test\n" + test_line + "\n"}.items():
        os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
        with open(os.path.join(repo, rel), "w", encoding="utf-8") as fh:
            fh.write(text)
    data = os.path.join(repo, "portfolio_data")
    os.mkdir(data)
    for name in ("nav.csv", "positions.csv"):
        shutil.copyfile(os.path.join(FIX, name), os.path.join(data, name))
    out = io.StringIO()
    with mock.patch.multiple(sync_public, ROOT=repo, TRADES_FILE=history, FORBIDDEN_STRINGS=("Jane Placeholder",),
                             tracked_files=lambda: [".gitignore", "tests/test_x.py"]), \
            mock.patch.object(tempfile, "tempdir", repo), mock.patch.object(sys, "argv", ["sync_public.py"]), \
            contextlib.redirect_stdout(out):
        try:
            sync_public.main()
        except SystemExit as e:
            return e.code, out.getvalue()
    return 0, out.getvalue()


def test_mirror_fills(tmp):
    """Intent: AGENTS.md, "Never put real fills ... in code, tests or fixtures"; a copied sale once reached a published test."""
    # One sale filled in two parts, and one of the broker's small currency sweeps.
    fills = [fill("0000aaaa.1234abcd.01.01", "2026-04-07", "SELL", 12, 41.87, sym="ACME.", ccy="USD", order="700000001"),
             fill("0000aaaa.1234abcd.02.01", "2026-04-07", "SELL", 18, 41.92, net=754.56125, sym="ACME.", ccy="USD", order="700000001"),
             fill("0000aaaa.1234abcd.03.01", "2026-04-07", "SELL", 3, 1.2743, sym="GBP.USD", ccy="USD", order="700000002", sec="CASH")]
    d = os.path.join(tmp, "history")
    ps.write("trades", ps.trade_rows(fills, fx, {}, "2026-04-08T08:00:00Z"), d)
    trades = ps.path_of("trades", d)
    history = sync_public.load_history(trades)

    def refused(text):
        with open(os.path.join(d, "x.py"), "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        return bool(sync_public.scan_fills(d, ["x.py"], history))
    for name, text in {
        "the whole sale at an invented price": 'fill("2026-04-07", "ACME", "SELL", 30, 44.0)',
        "one part under another ticker": 'fill("2026-04-07", "ZZZZ", "SELL", 12, 41.87)',
        "one part on another day": 'fill("2031-01-02", "ACME", "SELL", 12, 41.87)',
        "a CSV row": "2026-04-07T10:00:00Z,ACME.,SLD,18,44.0",
        "a sentence with the price rounded": "Sold ACME at 41.9 on 2026/04/07, 18 shares",
        "a date() call": "F(date(2026, 4, 7), 'ACME', 'SELL', 18, 44.0)",
        "a record over several lines": '{\n "price": 41.92,\n "side": "SELL",\n "size": 18,\n "symbol": "ACME",\n "time": "20260407"\n}',
        "a trade id": 'x = "0000aaaa.1234abcd.02.01"',
        "an order id": "x = 700000001",
        "an exact amount": "net = -754.56125",
    }.items():
        check(f"public sync: {name} is a copied fill", refused(text), text)
    for name, text in {
        "a market price on the day of a sale": 'closes = {"ACME": {"2026-04-07": 41.87}}',
        "another sale of the same share that day": 'fill("2026-04-07", "ACME", "SELL", 25, 44.0)',
        "a record that differs in one fact": '{\n "price": 44.0,\n "side": "SELL",\n "size": 18,\n "symbol": "ACME",\n "time": "20260407"\n}',
        "a number equal to a small currency sweep": 'fill("3", "2026-04-07", "SELL", 900, 0.8, sym="GBP.USD")',
    }.items():
        check(f"public sync: {name} is not a copied fill", not refused(text), text)

    code, out = dry_run(tmp, trades, 'fill("2026-04-07", "ACME", "SELL", 30, 44.0)')
    check("the public sync refuses a published test with a real fill and names the line, not the fill",
          code == 1 and "tests/test_x.py:2" in out and "ACME" not in out, out)
    code, out = dry_run(tmp, trades, 'fill("2026-04-07", "ACME", "SELL", 25, 44.0)')
    check("the public sync passes a published test with an invented fill", code == 0 and "2 files staged" in out, out)
    code, out = dry_run(tmp, os.path.join(tmp, "absent.csv"), "x = 1")
    check("the public sync refuses to run without the trade history", code == 1 and "no fills loaded" in out, out)

    real = sync_public.load_history()
    if real is None:
        print("skip  published files against the real trade history  (portfolio_data/ is not in the public mirror)")
        return
    files = [f for f in sync_public.tracked_files() if not sync_public.is_excluded(f) and os.path.isfile(os.path.join(ROOT, f))]
    hits = sync_public.scan_fills(ROOT, files, real)
    check("no published file holds a real fill; replace each one named here with invented data", hits == [], str(hits)[:600])


def test_mirror_account_values():
    """Intent: the publication allowlist must not expose NAV or holding quantities from the saved account."""
    data = os.path.join(ROOT, "portfolio_data")
    if not os.path.isdir(data):
        print("skip  published files against saved NAV and holdings  (portfolio_data/ is not in the public mirror)")
        return
    try:
        values = sync_public.load_account_values(data)
    except (OSError, ValueError, csv.Error, DecimalException):
        check("the private repository has readable NAV and holdings for the public-mirror guard", False)
        return
    files = [f for f in sync_public.tracked_files() if not sync_public.is_excluded(f) and os.path.isfile(os.path.join(ROOT, f))]
    hits = sync_public.scan_account_values(ROOT, files, values)
    check("no published file holds copied NAV or holding quantities", not hits,
          "\n".join(f"{path}:{line}: {kind}" for path, line, kind in hits[:20]))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        test_sync(tmp)
        test_transfer_tax(tmp)
        test_run_history(tmp)
        test_trading()
        test_average_cost(tmp)
        test_statistics()
        test_risk_contribution()
        test_history(tmp)
        test_dashboard(tmp)
        test_parity(tmp)
        test_capture(tmp)
        test_transcript(tmp)
        test_perf_agents()
        test_mirror(tmp)
        test_mirror_fills(tmp)
        test_mirror_account_values()
    print(f"{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
