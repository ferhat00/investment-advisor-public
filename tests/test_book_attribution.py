"""Offline tests for tools/book_attribution.py (holdings-based book attribution).

Prices, FX, fills and the book are synthetic and injected (no network, no broker); expected numbers are
hand-computed in the comments. Run: python tests/test_book_attribution.py
"""
import json
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import book_attribution as ba  # noqa: E402

# These fixtures price VWRP.L as the market proxy, whatever the policy benchmark is.
ba.PRIMARY = "VWRP.L"

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def near(a, b, tol=1e-6):
    return a is not None and abs(a - b) <= tol


IDX = pd.bdate_range("2026-11-02", "2026-11-06")   # t0..t4 = Mon..Fri
ASOF = "2026-11-06"


from served_prices import quoted  # noqa: E402


def ser(vals):
    return pd.Series([float(v) for v in vals], index=IDX)


# AAA.L: GBP line quoted in pence. BBB / CCC: USD lines with a moving USD->GBP rate.
AAA = quoted(ser([100, 102, 104, 103, 105]), "GBp")
FX = ser([0.80, 0.80, 0.78, 0.78, 0.80])
BBB = ser([50, 51, 52, 50, 55])
CCC = ser([50, 51, 52, 53, 54])


def _pair(s):
    return (s, s)


PX = {
    "AAA.L": (AAA, AAA),
    "BBB": (BBB, BBB * FX),
    "CCC": (CCC, CCC * FX),
    "VWRP.L": _pair(ser([100, 101, 102, 103, 104])),       # +4%
    "SPY": _pair(ser([200, 202, 204, 206, 210])),          # +5%
    "IGLT.L": _pair(ser([50, 50, 50, 50, 49])),            # -2%  -> 60/40 = 0.6*4 + 0.4*(-2) = +1.6%
}


def price_fn(y):
    if y not in PX:
        raise KeyError(y)
    return PX[y]


def book(qa=1000.0, qb=20.0, cash=2000.0, twr=None, as_of=ASOF, rows=None):
    # AAA per share in GBP = pence x 0.01 -> 1.05 at asof; BBB 20 x 44 = 880 (USD 55 x 0.80)
    return {"as_of": as_of, "nav": 123456.78, "cash": cash, "fx_rates_to_gbp": {"EUR": 0.85, "USD": 0.8},
            "rows": rows if rows is not None else [
                {"ticker": "AAA", "yahoo": "AAA.L", "currency": "GBP", "qty": qa, "gbp": qa * 1.05, "cluster": "uk"},
                {"ticker": "BBB", "yahoo": "BBB", "currency": "USD", "qty": qb, "gbp": qb * 44.0, "cluster": "us"}],
            "performance_twr": twr or {}, "drawdown": {"peak_nav": 4000.0, "peak_date": "20261103"}}


def fill(tid, sym, side, size, price, net, ccy, day, sec="STK"):
    return {"trade_id": tid, "symbol": sym, "sec_type": sec, "currency": ccy, "side": side, "size": size,
            "price": price, "trade_time": f"{day}T14:30:00Z", "net_amount": net, "commission": 1.0}


BUY_B = fill("1", "BBB", "BUY", 10, 52.0, 520.0, "USD", "2026-11-04")    # Wed t2, funded from cash


def build(b, fills, **kw):
    kw.setdefault("nd", 8)
    return ba.build(b, fills, price_fn, asof=ASOF, **kw)


# ---------------------------------------------------------------- 1. two instruments, one buy
def test_two_names_one_buy():
    """P_A (GBP/share) = 0.01 x pence: [1.00,1.02,1.04,1.03,1.05], Q_A = 1000.
    P_B = USD close x FX: [40, 40.8, 40.56, 39, 44]; Q_B = 10 on t0,t1 and 20 from t2 (the BUY, at the t2 close).
    Cash: C2..C4 = 2000; rolling back, C1 = C0 = 2000 + 10 x 40.56 = 2405.6.
    V0 = 1000+400+2405.6 = 3805.6; V1 = 1020+408+2405.6 = 3833.6; V2 = 1040+811.2+2000 = 3851.2; V3 = 3810."""
    out = build(book(), [BUY_B])
    w = out["windows"]["ytd"]
    r = [28 / 3805.6, 17.6 / 3833.6, -41.2 / 3851.2, 120 / 3810]        # (20+8) (20-2.4) (-10-31.2) (20+100)
    act = (1 + r[0]) * (1 + r[1]) * (1 + r[2]) * (1 + r[3]) - 1
    frozen = (1050 + 10 * 44 + 2405.6) / 3805.6 - 1                      # 3895.6/3805.6 - 1
    rp = w["returns_pct"]
    check("window starts at the first day", w["start"] == "2026-11-02" and w["days"] == 4, str(w["start"]))
    check("actual return matches hand", near(rp["actual"], act * 100), f"{rp['actual']} vs {act * 100}")
    check("frozen return matches hand", near(rp["frozen"], frozen * 100), f"{rp['frozen']} vs {frozen * 100}")
    check("benchmarks match hand", near(rp["benchmarks"]["VWRP.L"], 4.0) and near(rp["benchmarks"]["SPY"], 5.0)
          and near(rp["benchmarks"]["60/40"], 1.6), str(rp["benchmarks"]))
    d = w["decomposition_pp"]
    check("decomposition vs primary", d["vs"] == "VWRP.L" and near(d["total_excess"], act * 100 - 4.0)
          and near(d["inherited_book"], frozen * 100 - 4.0) and near(d["trading_effect"], (act - frozen) * 100))
    check("decomposition adds up exactly", near(d["total_excess"], d["inherited_book"] + d["trading_effect"], 1e-12))
    cl = {c["cluster"]: c for c in w["by_cluster_pp"]}
    check("cluster contributions sum to actual", near(sum(c["actual"] for c in cl.values()), act * 100))
    check("cluster frozen sums to frozen", near(sum(c["frozen"] for c in cl.values()), frozen * 100))
    craw_a = 20 / 3805.6 + 20 / 3833.6 - 10 / 3851.2 + 20 / 3810
    craw_b = 8 / 3805.6 - 2.4 / 3833.6 - 31.2 / 3851.2 + 100 / 3810
    k = act / (craw_a + craw_b)
    check("cluster contribution by hand (scaled to the compounded return)",
          near(cl["uk"]["actual"], craw_a * k * 100) and near(cl["us"]["actual"], craw_b * k * 100))
    check("trading effect by cluster = actual - frozen",
          near(cl["us"]["trading_effect"], cl["us"]["actual"] - cl["us"]["frozen"], 1e-9))
    cu = {c["currency"]: c for c in w["by_currency_pp"]}
    check("currency totals sum to actual", near(sum(c["total"] for c in cu.values()), act * 100))
    # USD line: local part uses q x P_{t-1} x local return, FX part is the remainder.
    #   value_prev = 400, 408, 811.2, 780; local returns 0.02, 52/51-1, 50/52-1, 0.10
    lb = (400 * 0.02 / 3805.6 + 408 * (52 / 51 - 1) / 3833.6 + 811.2 * (50 / 52 - 1) / 3851.2
          + 780 * 0.10 / 3810)
    check("USD local part by hand", near(cu["USD"]["local"], lb * k * 100), f"{cu['USD']['local']} vs {lb * k * 100}")
    check("USD fx part = total - local, and non-zero", near(cu["USD"]["fx"], craw_b * k * 100 - lb * k * 100)
          and abs(cu["USD"]["fx"]) > 0.01, str(cu["USD"]["fx"]))
    check("GBP line has no FX part", near(cu["GBP"]["fx"], 0.0) and near(cu["GBP"]["local"], craw_a * k * 100))
    check("cash line present", "cash" in cl and cl["cash"]["actual"] == 0)
    # custom window from t2 (base = t2 close): holdings frozen at Q_B = 20, C = 2000
    o2 = build(book(), [BUY_B], starts=["2026-11-04"])
    w2 = o2["windows"]["custom_2026-11-04"]
    f2 = (1050 + 880 + 2000) / (1040 + 811.2 + 2000) - 1
    check("custom window frozen matches hand", near(w2["returns_pct"]["frozen"], f2 * 100), str(w2["returns_pct"]))
    check("custom window actual == frozen (no trades after the base)",
          near(w2["returns_pct"]["actual"], w2["returns_pct"]["frozen"]))
    d2 = ba.build(book(), [BUY_B], price_fn, asof=ASOF)["windows"]["ytd"]
    vals = [d2["returns_pct"]["actual"], d2["decomposition_pp"]["trading_effect"]]
    check("default output is rounded to 2 decimals", all(round(v, 2) == v for v in vals), str(vals))
    dd = d2["decomposition_pp"]
    check("rounded decomposition still adds up",
          round(dd["total_excess"] - dd["inherited_book"] - dd["trading_effect"], 9) == 0, str(dd))


# ---------------------------------------------------------------- 2. no fills
def test_no_fills():
    out = build(book(), [])
    w = out["windows"]["ytd"]
    check("no fills: actual == frozen", near(w["returns_pct"]["actual"], w["returns_pct"]["frozen"], 1e-9))
    check("no fills: trading effect is zero", near(w["decomposition_pp"]["trading_effect"], 0.0, 1e-9))
    check("no fills: stated as a gap", any("no stock fills" in g for g in out["gaps"]))


# ---------------------------------------------------------------- 3. sold out before asof
def test_sold_out_name():
    """CCC (not in the book): 10 held on t0,t1, SELL 10 at the t2 close. P_C = USD close x FX = [40,40.8,40.56,
    41.34, 43.2]. Cash: C2..C4 = 3000, C0 = C1 = 3000 - 10 x 40.56 = 2594.4. Frozen keeps CCC to the end."""
    rows = [{"ticker": "AAA", "yahoo": "AAA.L", "currency": "GBP", "qty": 1000.0, "gbp": 1050.0, "cluster": "uk"}]
    sell = fill("9", "CCC", "SELL", 10, 52.0, 520.0, "USD", "2026-11-04")
    out = build(book(rows=rows, cash=3000.0), [sell])
    w = out["windows"]["ytd"]
    vf0 = 1000 + 400 + 2594.4
    cl = {c["cluster"]: c for c in w["by_cluster_pp"]}
    check("sold-out name carried in 'unclassified'", "unclassified" in cl, str(list(cl)))
    check("frozen contribution of the sold name by hand",
          near(cl["unclassified"]["frozen"], 10 * (43.2 - 40) / vf0 * 100), str(cl["unclassified"]["frozen"]))
    check("actual stops earning after the sale", cl["unclassified"]["actual"] < cl["unclassified"]["frozen"])
    check("sale shows up in the trading effect", w["decomposition_pp"]["trading_effect"] < -0.1,
          str(w["decomposition_pp"]))
    worst = w["by_ticker_trading_effect_pp"]["worst"]
    check("sold name is the worst trading-effect ticker", worst and worst[0]["ticker"] == "CCC", str(worst))
    check("no clamp gap for a clean reconstruction", not any("clamped" in g for g in out["gaps"]))


# ---------------------------------------------------------------- 4. currency-mismatch guard
def test_currency_guard():
    calls = []

    def pf(y):
        calls.append(y)
        return price_fn(y)
    rows = [{"ticker": "AAA", "yahoo": "AAA.L", "currency": "GBP", "qty": 1000.0, "gbp": 1050.0, "cluster": "uk"}]
    f = fill("5", "ZZZ", "SELL", 10, 100.0, 1000.0, "EUR", "2026-11-03")    # bare symbol quotes USD, fill is EUR
    out = ba.build(book(rows=rows), [f], pf, asof=ASOF, nd=8)
    check("mismatched instrument is never priced", "ZZZ" not in calls, str(calls))
    gap = [g for g in out["gaps"] if g.startswith("ZZZ")]
    check("mismatch listed in gaps with its weight",
          any("no symbol accepted" in g for g in gap) and any("average weight" in g for g in gap), str(gap))
    check("build still produces the window", "ytd" in out["windows"])


# ---------------------------------------------------------------- 5. negative rolled-back quantity
def test_negative_quantity():
    f = fill("7", "AAA", "BUY", 5000, 1.03, 5150.0, "GBP", "2026-11-04")   # book holds 1000: before = -4000
    out = build(book(), [f])
    check("negative quantity gives a named gap", any(g.startswith("AAA") and "clamped" in g for g in out["gaps"]),
          str(out["gaps"]))
    check("no crash and a window is still produced", "ytd" in out["windows"])


# ---------------------------------------------------------------- 6. reconciliation
def test_reconciliation():
    act = build(book(), [BUY_B])["windows"]["ytd"]["returns_pct"]["actual"]
    b = book(twr={"YTD": act / 100 + 0.01, "MTD": act / 100})          # reported = actual + 1pp
    rec = build(b, [BUY_B])["reconciliation"]
    check("residual = reconstructed - reported", near(rec["ytd"]["residual_pp"], -1.0), str(rec["ytd"]))
    check("within default tolerance", rec["within_tolerance"] is True)
    check("MTD reconciled", near(rec["mtd"]["residual_pp"], 0.0))
    out = build(b, [BUY_B], tolerance_pp=0.5)
    check("tight tolerance flips it", out["reconciliation"]["within_tolerance"] is False)
    check("beyond tolerance is a named gap, status degraded",
          any("beyond" in g for g in out["gaps"]) and out["status"] == "degraded")
    # peak_nav 4000 vs V at 2026-11-03 (t1) = 3833.6
    check("peak_nav_check_pct by hand", near(rec["peak_nav_check_pct"], (3833.6 / 4000 - 1) * 100), str(rec))
    check("cash weights reported", rec["cash_weight_pct"]["min"] > 0 and rec["cash_weight_pct"]["avg"] > 0)
    early = fill("2", "BBB", "BUY", 1, 50.0, 50.0, "USD", "2026-11-02")      # last fill 4 days before the book date
    o2 = build(book(), [early])
    check("late-fill gap when fills end >3 days before the book date",
          any("trades after 2026-11-02 are not in the export" in g for g in o2["gaps"]), str(o2["gaps"]))
    check("no late-fill gap when fills are recent",
          not any("not in the export" in g for g in build(book(), [BUY_B])["gaps"]))
    miss = build(book(), [BUY_B])["reconciliation"]
    check("missing reported TWR is not a pass", miss["within_tolerance"] is None)


# ---------------------------------------------------------------- 7. privacy
def test_privacy():
    qa, qb, cash = 777.0, 13.0, 98765.43
    rows = [{"ticker": "AAA", "yahoo": "AAA.L", "currency": "GBP", "qty": qa, "gbp": round(qa * 1.05, 2),
             "cluster": "uk"},
            {"ticker": "BBB", "yahoo": "BBB", "currency": "USD", "qty": qb, "gbp": round(qb * 44.0, 2),
             "cluster": "us"}]
    f = fill("3", "BBB", "BUY", 6, 31.4159, 188.4954, "USD", "2026-11-04")
    out = build(book(rows=rows, cash=cash, twr={"YTD": 0.01, "MTD": 0.01}), [f], nd=2)
    text = json.dumps(out)
    secrets = ["777.0", "98765.43", "123456.78", "31.4159", "188.4954", "815.85", "572.0", "4000.0"]
    leaked = [s for s in secrets if s in text]
    check("no quantities, prices, cash, NAV or amounts in the output", not leaked, str(leaked))
    check("output carries the documented keys",
          {"asof", "base_currency", "primary_benchmark", "inputs", "windows", "reconciliation", "status", "gaps",
           "read_me"} <= set(out))


# ---------------------------------------------------------------- 8. flows
def test_flows():
    """A 500 deposit at the t2 close: C1 = C0 = 2000 + 405.6 - 500 = 1905.6 (cash before the deposit and the buy)."""
    flows = [{"date": "2026-11-04", "amount_gbp": 500.0}]
    out = build(book(), [BUY_B], flows=flows)
    w = out["windows"]["ytd"]
    v0, v1, v2, v3 = 1000 + 400 + 1905.6, 1020 + 408 + 1905.6, 1040 + 811.2 + 2000, 3810
    act = (1 + 28 / v0) * (1 + 17.6 / v1) * (1 + (-41.2) / v2) * (1 + 120 / v3) - 1
    check("deposit changes the rolled-back cash (return by hand)", near(w["returns_pct"]["actual"], act * 100),
          f"{w['returns_pct']['actual']} vs {act * 100}")
    check("flows flagged as supplied", out["inputs"]["flows_supplied"] is True)
    base = build(book(), [BUY_B])
    check("no-flows run differs", not near(base["windows"]["ytd"]["returns_pct"]["actual"], act * 100, 1e-4))
    neg = build(book(cash=-500.0), [BUY_B])
    check("negative reconstructed cash asks for --flows", any("--flows" in g for g in neg["gaps"]), str(neg["gaps"]))


# ---------------------------------------------------------------- misc
def test_windows_and_skips():
    out = build(book(), [BUY_B], first_decision="2026-11-03", starts=["2026-10-01", "2026-11-06"])
    names = set(out["windows"])
    check("since_peak and since_first_decision windows", {"ytd", "since_peak", "since_first_decision"} <= names,
          str(names))
    check("start before first price skipped with a gap",
          "custom_2026-10-01" not in names and any("custom_2026-10-01" in g for g in out["gaps"]))
    check("start not before asof skipped with a gap",
          "custom_2026-11-06" not in names and any("custom_2026-11-06" in g for g in out["gaps"]))
    plain = build(book(), [])["windows"]["ytd"]["returns_pct"]["actual"]
    late = fill("4", "BBB", "BUY", 1, 55.0, 55.0, "USD", "2026-11-09")
    check("fill dated after asof is ignored",
          near(build(book(), [late])["windows"]["ytd"]["returns_pct"]["actual"], plain))
    cash_fill = fill("6", "GBP.USD", "BUY", 1000, 1.3, 1300.0, "USD", "2026-11-03", sec="CASH")
    check("CASH fills are ignored",
          near(build(book(), [cash_fill])["windows"]["ytd"]["returns_pct"]["actual"], plain))


# ---------------------------------------------------------------- round 2: mapping, bonds, FX, shapes
def ab(b, fills, extra=None, **kw):
    px = dict(PX)
    px.update(extra or {})

    def pf(y):
        if y not in px:
            raise KeyError(y)
        return px[y]
    kw.setdefault("nd", 8)
    return ba.build(b, fills, pf, asof=ASOF, **kw)


AAA_ROW = {"ticker": "AAA", "yahoo": "AAA.L", "currency": "GBP", "qty": 1000.0, "gbp": 1050.0, "cluster": "uk"}


def test_bond_value_tracking():
    """Row ticker is a description, qty = face/1000 (units differ from the fill's face value). Tracked by GBP value:
    value 600 at asof, BUY (net 400) at the t2 close -> 600 from t2, 200 before; cash before the buy = 2000 + 400.
    V = [3600, 3620, 3640, 3630, 3650]; only AAA earns: r = 20/3600, 20/3620, -10/3640, 20/3630."""
    row = {"ticker": "XMPL GOVT 0.875 Jan31'30 XMPLID1", "currency": "GBP", "qty": 0.6, "gbp": 600.0, "cluster": "bonds"}
    f = fill("20", "XMPL", "BUY", 10000, 4.0, 400.0, "GBP", "2026-11-04", sec="BOND")
    out = ab(book(rows=[AAA_ROW, row]), [f])
    w = out["windows"]["ytd"]
    act = (1 + 20 / 3600) * (1 + 20 / 3620) * (1 - 10 / 3640) * (1 + 20 / 3630) - 1
    check("bond: value-based rollback by hand (no double count)", near(w["returns_pct"]["actual"], act * 100),
          f"{w['returns_pct']['actual']} vs {act * 100}")
    cl = {c["cluster"]: c for c in w["by_cluster_pp"]}
    check("bond fill matched to the description row (one line, no stray cluster)",
          "bonds" in cl and "unclassified" not in cl, str(list(cl)))
    check("bond is listed as unpriced with its weight", any("unpriced" in g and "average weight" in g
                                                          for g in out["gaps"]))
    avg = sum(a / b for a, b in ((1000, 1200), (1020, 1220), (1040, 1640), (1030, 1630))) / 4 * 100
    check("coverage: priced weight by hand", near(out["coverage"]["priced_weight_pct"], avg, 1e-5)
          and out["coverage"]["n_unpriced"] == 1 and out["coverage"]["n_instruments"] == 2, str(out["coverage"]))
    check("status_reason names the unpriced category", out["status"] == "degraded"
          and "unpriced" in out["status_reason"], str(out["status_reason"]))
    out2 = ab(book(rows=[AAA_ROW, dict(row, gbp=0.0, qty=0.0)]), [f])
    check("bond: clamp at zero with a gap when the rollback goes negative",
          any(g.startswith("XMPL GOVT") and "clamped" in g for g in out2["gaps"]))


def test_trusted_proxy_and_fx_fn():
    # trusted proxy: EUR-traded line priced off a USD series; stays priced, reported in the proxy's currency
    row = {"ticker": "HY9H", "yahoo": "BBB", "currency": "EUR", "qty": 20.0, "gbp": 880.0, "cluster": "us"}
    f = fill("30", "HY9H", "BUY", 5, 40.0, 200.0, "EUR", "2026-11-03")
    out = ab(book(rows=[AAA_ROW, row]), [f])
    check("trusted proxy stays priced", out["coverage"]["n_unpriced"] == 0 and out["mapping"] == [], str(out["gaps"]))
    check("trusted proxy reported in the proxy's quote currency",
          {c["currency"] for c in out["windows"]["ytd"]["by_currency_pp"]} == {"GBP", "USD"})
    # sold-out proxy anchored with fx_fn on the fill currency: P(t2) = 600/10 x 0.9 = 54 GBP
    ba.IBKR_YAHOO["XPRX"] = "CCC"
    try:
        calls = []

        def fxf(c, d):
            calls.append(c)
            return 0.9
        sell = fill("31", "XPRX", "SELL", 10, 60.0, 600.0, "EUR", "2026-11-04")
        out = ab(book(rows=[AAA_ROW], cash=3000.0), [sell], fx_fn=fxf)
    finally:
        del ba.IBKR_YAHOO["XPRX"]
    p0, p4 = 54 * 40 / 40.56, 54 * 43.2 / 40.56
    vf0 = 1000 + 10 * p0 + (3000 - 10 * 54)
    cl = {c["cluster"]: c for c in out["windows"]["ytd"]["by_cluster_pp"]}
    check("fx_fn used for the sold-out proxy anchor", "EUR" in calls and near(
        cl["unclassified"]["frozen"], 10 * (p4 - p0) / vf0 * 100), f"{calls} {cl.get('unclassified')}")
    check("sold-out proxy is priced, not dropped", out["coverage"]["n_unpriced"] == 0)


def test_suffix_inference():
    # by exchange, HK zero-pad: '700' on SEHK in HKD -> 0700.HK (local HKD, gbp = 0.1 x local)
    hk = ser([38, 39, 40, 41, 42])
    row = {"ticker": "700", "currency": "HKD", "qty": 100.0, "gbp": 420.0, "cluster": "cn"}
    f = fill("40", "700", "BUY", 10, 40.0, 400.0, "HKD", "2026-11-04")
    f["exchange"] = "SEHK"
    out = ab(book(rows=[AAA_ROW, row]), [f], {"0700.HK": (hk, hk * 0.1)})
    check("exchange inference with .HK zero-pad", out["mapping"] == [{"ticker": "700", "yahoo": "0700.HK",
                                                                      "basis": "exchange"}], str(out["mapping"]))
    check("inferred count in coverage", out["coverage"]["n_inferred"] == 1 and out["coverage"]["n_unpriced"] == 0)
    # by currency, pence: GBP line, bare ticker; fill price 2.05 (pounds) vs 205 pence close -> ratio/100 in band
    xs = quoted(ser([200, 202, 205, 206, 208]), "GBp")
    row2 = {"ticker": "XYZ", "currency": "GBP", "qty": 100.0, "gbp": 208.0, "cluster": "uk"}
    f2 = fill("41", "XYZ", "BUY", 10, 2.05, 20.5, "GBP", "2026-11-04")
    out = ab(book(rows=[AAA_ROW, row2]), [f2], {"XYZ.L": (xs, xs)})
    check("currency inference with the pence ratio", out["mapping"] == [{"ticker": "XYZ", "yahoo": "XYZ.L",
                                                                         "basis": "currency"}], str(out["mapping"]))
    # sanity check rejects the wrong candidate (.DE close is 10x the fill price), accepts .PA
    f3 = fill("42", "QQQX", "SELL", 10, 20.0, 200.0, "EUR", "2026-11-04")
    de, pa = ser([200, 200, 200, 200, 200]), ser([19, 19.5, 20, 20.5, 21])
    out = ab(book(rows=[AAA_ROW]), [f3], {"QQQX.DE": (de, de), "QQQX.PA": (pa, pa)})
    check("price sanity check rejects a wrong candidate", out["mapping"] == [{"ticker": "QQQX", "yahoo": "QQQX.PA",
                                                                              "basis": "currency"}], str(out["mapping"]))
    out = ab(book(rows=[AAA_ROW]), [f3], {"QQQX.DE": (de, de)})
    check("no candidate accepted -> unpriced with a named gap", out["mapping"] == []
          and any("QQQX" in g and "no symbol accepted" in g and "EUR" in g for g in out["gaps"]), str(out["gaps"]))
    # USD fills on the LSE match USD quotes even though the venue also lists sterling lines.
    ls = quoted(ser([9, 9.5, 10, 10.5, 11]), "USD")
    f4 = fill("43", "LSEX", "SELL", 10, 10.0, 100.0, "USD", "2026-11-04")
    f4["exchange"] = "LSEETF"
    out = ab(book(rows=[AAA_ROW]), [f4], {"LSEX.L": (ls, ls)})
    check("USD fill matches a USD London quote without a currency gap",
          out["mapping"] == [{"ticker": "LSEX", "yahoo": "LSEX.L", "basis": "exchange"}]
          and out["coverage"]["n_unpriced"] == 0, str(out["gaps"]))


def test_shapes_and_asof():
    b = book(twr=[0.1, 0.2])
    b["drawdown"] = ["x"]
    out = ab(b, [BUY_B])
    check("list-shaped performance_twr / drawdown degrade to gaps", any("performance_twr" in g for g in out["gaps"])
          and any("drawdown" in g for g in out["gaps"]) and "ytd" in out["windows"]
          and out["reconciliation"]["within_tolerance"] is None)
    out = ab({"as_of": ASOF, "cash": 100.0}, [])
    check("book with no rows degrades to a gap", any("no rows" in g for g in out["gaps"]), str(out["gaps"]))
    try:
        ba.build(book(), [], price_fn, asof="2026-11-05")
        err = None
    except ValueError as ex:
        err = str(ex)
    check("asof different from the book date is refused", err is not None and "snapshot" in err, str(err))
    cov = ab(book(), [BUY_B])["coverage"]
    check("coverage block present", cov["priced_weight_pct"] == 100.0 and cov["n_unpriced"] == 0
          and cov["n_instruments"] == 2 and cov["n_inferred"] == 0, str(cov))
    check("mapping key present", ab(book(), [BUY_B])["mapping"] == [])


def test_series():
    plain = build(book(), [BUY_B])
    check("series key absent by default", "series" not in plain)
    out = build(book(), [BUY_B], with_series=True)
    sr = out["series"]
    r = [0.0, 28 / 3805.6, 17.6 / 3833.6, -41.2 / 3851.2, 120 / 3810]        # t0 has no return
    check("series carries the attribution calendar and daily returns by hand",
          sr["dates"] == [d.strftime("%Y-%m-%d") for d in IDX] and all(near(a, b, 1e-9) for a, b in zip(sr["actual_daily_ret"], r)),
          str(sr["actual_daily_ret"]))


# ---------------------------------------------------------------- G-04: weekly factor regression
def reg_world(weeks, noise=0.0, seed=1, with_growth=True, alpha=0.001, bm=1.5, bg=0.8, bu=0.3):
    """One-instrument book, no cash, one move per ISO week (on the Wednesday), so weekly compounding is exact.
    Weekly market m, growth tilt g (QQQ = m + g) and USD-in-GBP u are drawn once; the book's move that day is
    alpha + bm m + bg g + bu u (+ noise). Returns (book, price_fn, y, m)."""
    rng = np.random.default_rng(seed)
    ix = pd.bdate_range("2026-01-05", periods=5 * weeks)                 # Monday start
    m, g, u = (rng.normal(0, s_, weeks) for s_ in (0.02, 0.012, 0.006))
    y = alpha + bm * m + bg * g + bu * u + (rng.normal(0, noise, weeks) if noise else 0.0)

    def path(moves, start=100.0):
        r = np.zeros(len(ix))
        r[2::5] = moves                                                  # Wednesdays
        return pd.Series(start * np.cumprod(1.0 + r), index=ix)
    book_px, mkt, qqq, fx = path(y), path(m), path(m + g), path(u, 0.8)
    spy_local = pd.Series(100.0, index=ix)
    table = {"AAA.L": (quoted(book_px, "GBp"), book_px), "VWRP.L": (mkt, mkt), "SPY": (spy_local, spy_local * fx),
             "IGLT.L": (spy_local, spy_local)}
    if with_growth:
        table["QQQ"] = (qqq, qqq)

    def pf(tk):
        if tk not in table:
            raise KeyError(tk)
        return table[tk]
    b = {"as_of": ix[-1].strftime("%Y-%m-%d"), "cash": 0.0, "rows": [
        {"ticker": "AAA", "yahoo": "AAA.L", "currency": "GBP", "qty": 10.0, "gbp": 5000.0, "cluster": "uk"}]}
    return b, pf, y, m


def test_factor_regression_unit():
    """x = [1,2,3,4], y = [2,4,5,7]: xbar 2.5, ybar 4.5, Sxy = 8, Sxx = 5 -> beta 1.6, alpha 4.5 - 4 = 0.5;
    fitted 2.1, 3.7, 5.3, 6.9 -> residuals -0.1, 0.3, -0.3, 0.1, SSR 0.2; Syy 13 -> R2 = 1 - 0.2/13;
    residual sd = sqrt(0.2 / (4 - 2)) = 0.316228. One block start only (n = block), so the interval collapses."""
    r = ba.factor_regression([2, 4, 5, 7], [[1], [2], [3], [4]], ["x"], block=4, n_boot=50)
    check("unit: OLS by hand", near(r["alpha"], 0.5, 1e-9) and near(r["beta"]["x"], 1.6, 1e-9)
          and near(r["r_squared"], 1 - 0.2 / 13, 1e-9) and near(r["resid_sd"], 0.316227766, 1e-8) and r["n"] == 4,
          str(r))
    check("unit: degenerate bootstrap collapses on the point", near(r["beta_ci"]["x"][0], 1.6, 1e-9)
          and near(r["beta_ci"]["x"][1], 1.6, 1e-9) and near(r["alpha_ci"][0], 0.5, 1e-9))


def test_factor_regression_block():
    nd = 8
    b, pf, y, m = reg_world(20)
    out = ba.build(b, [], pf, nd=nd)
    fr = out["windows"]["ytd"]["factor_regression"]
    check("reg: 20 weekly observations, weekly frequency", fr["n_weeks"] == 20 and fr["frequency"] == "weekly"
          and fr["block_weeks"] == 4, str(fr["n_weeks"]))
    bt = fr["beta"]
    check("reg: exact recovery of betas", near(bt["market"]["value"], 1.5, 1e-7) and near(
        bt["growth_tilt"]["value"], 0.8, 1e-7) and near(bt["usd"]["value"], 0.3, 1e-7), str(bt))
    check("reg: exact recovery of alpha (0.1% a week) and R2 = 1", near(fr["alpha_pct_per_week"]["value"], 0.1, 1e-7)
          and near(fr["alpha_pct_annualised"]["value"], 5.2, 1e-6) and near(fr["r_squared"], 1.0, 1e-9), str(fr))
    check("reg: intervals collapse on the point estimates", all(
        near(bt[k]["ci95"][0], bt[k]["ci95"][1], 1e-6) for k in bt)
        and near(fr["alpha_pct_per_week"]["ci95"][0], fr["alpha_pct_per_week"]["ci95"][1], 1e-6))
    check("reg: alpha does not span zero, reading states a gain",
          fr["alpha_spans_zero"] is False
          and "gained about 5% a year (95% interval 5% to 5%)" in fr["reading"], fr["reading"])   # 0.001 x 52
    check("reg: proxies named", fr["proxies"]["growth_tilt"] == "QQQ minus VWRP.L"
          and fr["proxies"]["market"] == "VWRP.L")
    # noisy case
    b, pf, y, m = reg_world(30, noise=0.01, seed=3)
    o1 = ba.build(b, [], pf, nd=nd)["windows"]["ytd"]["factor_regression"]
    o2 = ba.build(b, [], pf, nd=nd)["windows"]["ytd"]["factor_regression"]
    inside = all(o1["beta"][k]["ci95"][0] <= o1["beta"][k]["value"] <= o1["beta"][k]["ci95"][1] for k in o1["beta"])
    wide = all(o1["beta"][k]["ci95"][1] > o1["beta"][k]["ci95"][0] for k in o1["beta"])
    check("reg noise: point estimates inside positive-width intervals", inside and wide and o1["r_squared"] < 1,
          str(o1["beta"]))
    check("reg noise: seeded result is identical on a second call", json.dumps(o1) == json.dumps(o2))
    check("reg: note absent at n >= 26", "note" not in o1 and o1["n_weeks"] == 30)
    d = o1["excess_decomposition_pp"]
    hand = float((y - m).sum() * 100)
    check("reg: decomposition parts add to total", near(d["market_beta_gap"] + d["growth_tilt"] + d["usd"]
                                                       + d["alpha"], d["total"], 1e-9), str(d))
    check("reg: total equals the hand-summed weekly (book - market) x 100", near(d["total"], hand, 1e-6),
          f"{d['total']} vs {hand}")
    # at the default precision the rounded parts still add to the total exactly
    d2 = ba.build(b, [], pf)["windows"]["ytd"]["factor_regression"]["excess_decomposition_pp"]
    check("reg: adds up at 2-decimal output", near(d2["market_beta_gap"] + d2["growth_tilt"] + d2["usd"]
                                                  + d2["alpha"], d2["total"], 1e-9), str(d2))
    # note when n < 26
    b, pf, y, m = reg_world(20, noise=0.01, seed=3)
    f20 = ba.build(b, [], pf)["windows"]["ytd"]["factor_regression"]
    check("reg: note present at n < 26", f20.get("note") == "fewer than 26 weeks: indicative only", str(f20.get("note")))
    # fewer than 12 weeks
    b, pf, y, m = reg_world(8)
    out = ba.build(b, [], pf)
    check("reg: < 12 weeks -> no block, gap, status_reason", "factor_regression" not in out["windows"]["ytd"]
          and any("regression skipped" in g and "8 weekly" in g for g in out["gaps"])
          and "regression" in out["status_reason"], str(out["gaps"]))
    # growth proxy missing
    b, pf, y, m = reg_world(20, with_growth=False)
    out = ba.build(b, [], pf, starts=["2026-02-06"])
    regs = [g for g in out["gaps"] if "regression" in g]
    check("reg: missing growth proxy -> one gap naming it, no block in any window",
          len(regs) == 1 and "QQQ" in regs[0] and len(out["windows"]) >= 2
          and all("factor_regression" not in w for w in out["windows"].values()), str(regs))
    check("reg: missing proxy lands in status_reason", "regression" in out["status_reason"])


def test_sold_bond_cluster():
    """A bond no longer held has no book row to carry a cluster: its BOND fills place it in rates duration."""
    f = [fill("21", "XXGOV", "BUY", 1000, 90.0, 900.0, "GBP", "2026-11-03", sec="BOND"),
         fill("22", "XXGOV", "SELL", 1000, 91.0, 910.0, "GBP", "2026-11-05", sec="BOND")]
    cl = {c["cluster"] for c in ab(book(rows=[AAA_ROW]), f)["windows"]["ytd"]["by_cluster_pp"]}
    check("sold bond is in rates_duration, not unclassified",
          "rates_duration" in cl and "unclassified" not in cl, str(sorted(cl)))


if __name__ == "__main__":
    test_two_names_one_buy()
    test_no_fills()
    test_sold_out_name()
    test_currency_guard()
    test_negative_quantity()
    test_reconciliation()
    test_privacy()
    test_flows()
    test_windows_and_skips()
    test_bond_value_tracking()
    test_sold_bond_cluster()
    test_trusted_proxy_and_fx_fn()
    test_suffix_inference()
    test_shapes_and_asof()
    test_series()
    test_factor_regression_unit()
    test_factor_regression_block()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
