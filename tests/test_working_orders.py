"""Offline tests for tools/working_orders.py and its wiring (portfolio_context, holdings_review).

Fixtures are built in code with invented tickers, DEC ids and numbers; no network, no broker (the orders are
only parsed from dicts, never fetched). Expected values are hand-computed in the comments.
Run: python tests/test_working_orders.py
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import holdings_review as hr  # noqa: E402
import portfolio_context as pc  # noqa: E402
import working_orders as wo  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def O(oid, desc, status="NEW", side=None, rem="10", total="10", price="217.68",
      sec="MidPrice 217.68, Day", **extra):
    o = {"order_id": oid, "order_status": status, "order_type": "MIDPRICE", "limit_price": price,
         "total_shares_qty": total, "cum_shares_qty": "0", "remaining_shares_qty": rem,
         "primary_description": desc, "secondary_description": sec, "order_time": "2026-08-04T09:36:38Z"}
    if side:
        o["side"] = side
    o.update(extra)
    return o


def E(i, date, tickers, stance, outcome="open"):
    return {"id": i, "date": date, "tickers": tickers, "stance_raw": stance, "review_by": None,
            "outcome_raw": outcome, "v2": {}}


def W(ticker, side):
    return {"order_id": 1, "ticker": ticker, "side": side, "working": True, "status": "NEW"}


def item(res, ticker):
    return next((x for x in res["items"] if x["ticker"] == ticker), None)


# ---------------------------------------------------------------- 1-3. parse_orders
def test_parse():
    r = wo.parse_orders(None)
    check("parse: None -> not read", r["read"] is False and r["orders"] == [] and r["working"] == [], str(r))
    for raw in ([], {"orders": []}):
        r = wo.parse_orders(raw)
        check(f"parse: empty {type(raw).__name__} -> read, none", r["read"] is True and r["orders"] == []
              and r["working"] == [] and r["unparsed"] == 0, str(r))

    # the real sample's shape, invented numbers
    r = wo.parse_orders({"orders": [O(11, "Buy 10 NBIS", side="BUY", rem="10", total="10", price="217.68")]})
    o = r["orders"][0]
    check("parse: NBIS buy", o["ticker"] == "NBIS" and o["side"] == "BUY" and o["tif"] == "Day"
          and o["status"] == "NEW" and o["working"] is True and o["order_id"] == 11, str(o))
    check("parse: quantities are floats", o["total_qty"] == 10.0 and o["remaining_qty"] == 10.0
          and o["limit_price"] == 217.68 and o["order_type"] == "MIDPRICE", str(o))
    check("parse: working subset", r["working"] == r["orders"] and r["gaps"] == [], str(r["gaps"]))

    # side from the description when the field is absent
    o = wo.parse_orders([O(12, "Sell 5 ABC")])["orders"][0]
    check("parse: side from description, bare list", o["side"] == "SELL" and o["ticker"] == "ABC", str(o))

    # comma in the quantity, trailing-dot ticker, GTC
    o = wo.parse_orders([O(21, "Sell 1,200 RR. ", total="1,200", rem="1,200", sec="Limit 9.5, GTC")])["orders"][0]
    check("parse: 'Sell 1,200 RR.'", o["ticker"] == "RR." and o["side"] == "SELL" and o["tif"] == "GTC"
          and o["total_qty"] == 1200.0 and o["working"] is True, str(o))
    o = wo.parse_orders([O(22, "Buy 3 ASML@SMART")])["orders"][0]
    check("parse: venue stripped", o["ticker"] == "ASML", str(o))
    o = wo.parse_orders([O(23, "Buy 3 FOO", ticker="BAR")])["orders"][0]
    check("parse: explicit ticker field wins", o["ticker"] == "BAR", str(o))
    o = wo.parse_orders([O(24, "Buy 3 FOO", sec="Limit 9.5")])["orders"][0]
    check("parse: no tif when the last part is not one", o["tif"] is None, str(o))

    r = wo.parse_orders([O(31, "Buy 1 AAA", status="FILLED", rem="0"),
                         O(32, "Buy 1 BBB", status="CANCELLED"),
                         O(33, "Buy 1 CCC", status="NEW", rem="0"),
                         O(34, "Buy 1 DDD", status="PARTIALLY_FILLED", rem="4"),
                         O(35, "Buy 1 EEE", status="Mystery"),
                         O(36, "garbled text", ),
                         O(37, "Buy 1 GGG", status="REJECTED")])
    st = {o["order_id"]: o for o in r["orders"]}
    check("parse: FILLED / CANCELLED / NEW-with-0-left / REJECTED not working",
          not st[31]["working"] and not st[32]["working"] and not st[33]["working"] and not st[37]["working"],
          str([(k, v["working"]) for k, v in st.items()]))
    check("parse: PARTIALLY_FILLED working", st[34]["working"] is True and st[34]["remaining_qty"] == 4.0)
    check("parse: unknown status is working and named in gaps", st[35]["working"] is True
          and any("35" in g and "MYSTERY" in g for g in r["gaps"]), str(r["gaps"]))
    check("parse: unparseable order counted, gap names its id only", r["unparsed"] == 1 and 36 not in st
          and any(g.startswith("order 36") and "garbled" not in g for g in r["gaps"]), str(r["gaps"]))
    check("parse: working = 34 and 35", sorted(o["order_id"] for o in r["working"]) == [34, 35],
          str([o["order_id"] for o in r["working"]]))
    try:
        wo.parse_orders("junk")
        check("parse: a string is refused", False)
    except ValueError:
        check("parse: a string is refused", True)


# ---------------------------------------------------------------- 4. reconcile
ASOF = "2026-03-11"
ROWS = [{"ticker": t, "yahoo": t, "qty": 5.0} for t in ("AAA", "BBB", "CCC", "FFF", "GGG", "HHH", "III")]
ENTRIES = [
    E("DEC-1", "2026-03-01", "AAA", "EXIT at 1"),                      # open sell on a held line: 10 days
    E("DEC-2", "2026-03-02", "BBB", "PASS at 1"),                      # held against avoid
    E("DEC-3", "2026-02-01", "CCC", "EXIT at 1"),                      # older sell ...
    E("DEC-4", "2026-03-01", "CCC", "BUY at 1"),                       # ... latest is BUY: nothing
    E("DEC-5", "2026-03-03", "DDD", "HOLD at 1"),                      # DDD is not held: not_held_against_hold
    E("DEC-6", "2026-03-01", "FFF", "EXIT at 1"),                      # the open one: 10 days
    E("DEC-7", "2026-03-05", "FFF", "EXIT at 1", outcome="declined — user kept it"),  # closed: ignored
    E("DEC-8", "2026-02-01", "GGG", "EXIT at 1"),
    E("DEC-9", "2026-03-04", "BOOK", "DE-RISK: EXIT GGG, HOLD HHH"),   # book call, later than DEC-8
    E("DEC-10", "2026-02-01", "HHH", "EXIT at 1"),
    E("DEC-11", "2026-03-01", "III", "EXIT at 1"),
    E("DEC-12", "2026-03-20", "III", "BUY at 1"),                      # after asof
]


def test_reconcile():
    res = wo.reconcile(ROWS, ENTRIES, [W("AAA", "SELL")], asof=ASOF)
    a = item(res, "AAA")
    check("recon: held + open EXIT", a and a["status"] == "held_with_open_sell_call" and a["decision"] == "DEC-1"
          and a["stance"] == "EXIT" and a["scope"] == "ticker" and a["decision_date"] == "2026-03-01", str(a))
    check("recon: days since decision 03-01 -> 03-11 = 10", a["days_since_decision"] == 10, str(a))
    check("recon: resting sell True, resting buy False", a["resting_sell"] is True and a["resting_buy"] is False)
    res0 = wo.reconcile(ROWS, ENTRIES, [], asof=ASOF)
    check("recon: resting sell False when none rests", item(res0, "AAA")["resting_sell"] is False)
    resn = wo.reconcile(ROWS, ENTRIES, None, asof=ASOF)
    check("recon: resting None when orders not read", item(resn, "AAA")["resting_sell"] is None
          and item(resn, "AAA")["resting_buy"] is None)
    resb = wo.reconcile(ROWS, ENTRIES, [W("AAA", "BUY")], asof=ASOF)
    check("recon: a resting BUY is not a resting sell", item(resb, "AAA")["resting_sell"] is False
          and item(resb, "AAA")["resting_buy"] is True)

    b = item(res, "BBB")
    check("recon: held + PASS", b and b["status"] == "held_against_avoid" and b["stance"] == "PASS", str(b))
    check("recon: latest BUY after older EXIT -> nothing", item(res, "CCC") is None)
    d = item(res, "DDD")
    check("recon: not held + HOLD", d and d["status"] == "not_held_against_hold" and d["decision"] == "DEC-5",
          str(d))
    f = item(res, "FFF")
    check("recon: closed (declined) EXIT ignored, older open used", f and f["decision"] == "DEC-6"
          and f["days_since_decision"] == 10, str(f))
    g = item(res, "GGG")
    check("recon: book DE-RISK after EXIT -> scope book", g and g["decision"] == "DEC-9" and g["scope"] == "book"
          and g["status"] == "held_with_open_sell_call" and g["stance"] == "DE-RISK", str(g))
    check("recon: HOLD leg of the book call -> no item (older EXIT superseded)", item(res, "HHH") is None)
    i = item(res, "III")
    check("recon: asof excludes the later BUY", i and i["decision"] == "DEC-11", str(i))
    check("recon: without asof the later BUY wins", item(wo.reconcile(ROWS, ENTRIES, None), "III") is None
          and item(wo.reconcile(ROWS, ENTRIES, None), "AAA")["days_since_decision"] is None)
    check("recon: counts", res["counts"] == {"held_against_avoid": 1, "held_with_open_sell_call": 4,
                                              "not_held_against_hold": 1}, str(res["counts"]))
    check("recon: sorted by status then ticker",
          [(x["status"], x["ticker"]) for x in res["items"]] == sorted((x["status"], x["ticker"])
                                                                      for x in res["items"]))
    # window: DEC-6 / DEC-1 are 10 days old, DEC-9 7 days: a 8-day window keeps only the book call
    rw = wo.reconcile(ROWS, ENTRIES, None, asof=ASOF, window_days=8)
    check("recon: window_days drops old decisions", item(rw, "AAA") is None and item(rw, "GGG") is not None,
          str([x["ticker"] for x in rw["items"]]))
    # stale marker: every decision in the fixture is 7 or 10 days old. stale_days 8 marks the 10-day
    # ones only; the default 30 marks none; counts_recent drops the stale ones
    rs = wo.reconcile(ROWS, ENTRIES, None, asof=ASOF, stale_days=8)
    ages = {x["ticker"]: (x["days_since_decision"], x["stale"]) for x in rs["items"]}
    check("recon: stale is days_since_decision > stale_days",
          all(st == (age > 8) for age, st in ages.values()) and any(st for _, st in ages.values()), str(ages))
    check("recon: counts_recent leaves stale items out",
          sum(rs["counts_recent"].values()) == sum(1 for _, st in ages.values() if not st)
          and sum(rs["counts"].values()) == len(ages), str(rs["counts_recent"]))
    check("recon: default 30 days marks none here; no asof -> stale None",
          not any(x["stale"] for x in res["items"]) and res["stale_days"] == 30
          and item(wo.reconcile(ROWS, ENTRIES, None), "AAA")["stale"] is None)
    # the legacy log's coined words count as the token they stand for (source: the ask to read them as the scorer does)
    rl = wo.reconcile([{"ticker": t, "qty": 1} for t in ("LTR", "LNE")],
                      [E("DEC-936", "2026-03-01", "LTR", "TRIM-TO-CAP / DE-RISK — finish the second cut to the sector cap now"),
                       E("DEC-925", "2026-03-01", "LNE", "NEITHER / PASS on the pair · watch only")], None, asof=ASOF)
    check("recon: legacy TRIM-TO-CAP is an open sell call, NEITHER a pass",
          {x["ticker"]: (x["status"], x["stance"]) for x in rl["items"]}
          == {"LTR": ("held_with_open_sell_call", "TRIM"), "LNE": ("held_against_avoid", "PASS")}, str(rl["items"]))
    text = " ".join(res["read_me"]).lower()
    check("recon: read_me caveats", "waiting on the broker" in text and "trim" in text and "book-level" in text
          and "not a recommendation" in text.replace("nothing here is a recommendation", "not a recommendation"))


# ---------------------------------------------------------------- 5. portfolio_context.build
NAV = 100000.0


def raw_book():
    fxr = {"GBP": 1.0, "USD": 0.5}
    return {
        "as_of": "2026-11-11",
        "summary": {"net_liquidation": NAV, "total_cash_value": 10000.0, "currency": "GBP",
                    "gross_position_value": 0.0, "leverage": 0.0, "initial_margin": 0.0},
        "balances": [{"currency": c, "exchange_rate": r, "net_liquidation_value": 0.0} for c, r in fxr.items()]
        + [{"currency": "BASE", "exchange_rate": 1.0, "net_liquidation_value": NAV}],
        "positions": [{"contract_description": d, "currency": c, "market_value": mv, "average_price": 10.0,
                       "position": 1, "market_price": 10.0, "unrealized_pnl": 0.0}
                      for d, c, mv in [("AAA", "GBP", 50000.0), ("BBB", "USD", 60000.0)]],
        "performance_twr": {"cps": {}, "nav_peak_ytd": 123456.0, "nav_peak_ytd_date": "2026-10-01",
                            "nav_now": NAV},
    }


STANDING = [{"ticker": "AAA", "prior_qty": 3, "ordered_qty_delta": -2},
            {"ticker": "BBB", "prior_qty": 0, "ordered_qty_delta": 1}]
OLD_KEYS = ("as_of", "source", "base_currency", "wrapper", "nav", "cash", "cash_pct", "equity_gbp", "n_positions",
            "fx_rates_to_gbp", "reconciliation", "nav_source_discrepancy", "performance_twr", "drawdown", "clusters",
            "taxonomy", "classification", "policy", "drawdown_rung", "cluster_caps", "cluster_floors",
            "cash_limits", "cash_rule", "ai_cluster_rule", "ai_cluster_pct", "gold_sleeve_rule",
            "memory_basket_rule", "fx_exposure_gbp", "execution_scorecard", "execution_summary", "rows")


def test_context():
    ctx = pc.build(raw_book(), orders=STANDING)
    wob = ctx["working_orders"]
    check("ctx: orders not read by default", wob["read"] is False and wob["count"] is None
          and wob["orders"] is None and "not read" in wob["note"], str(wob))
    check("ctx: resting None on every scorecard row", [s["resting"] for s in ctx["execution_scorecard"]]
          == [None, None], str(ctx["execution_scorecard"]))
    check("ctx: decisions not supplied", ctx["differs_from_last_decision"]["items"] is None
          and "not supplied" in ctx["differs_from_last_decision"]["note"])
    check("ctx: every pre-existing key still present", all(k in ctx for k in OLD_KEYS),
          str([k for k in OLD_KEYS if k not in ctx]))
    check("ctx: scorecard status unchanged (AAA 1-3=-2 == ordered -> full; BBB 1-0=1 -> full)",
          [s["status"] for s in ctx["execution_scorecard"]] == ["full", "full"])

    orders = {"orders": [O(41, "Sell 2 AAA", side="SELL", rem="2", total="2")]}
    ctx = pc.build(raw_book(), orders=STANDING, orders_raw=orders)
    wob = ctx["working_orders"]
    check("ctx: working block read", wob["read"] is True and wob["count"] == 1 and wob["unparsed"] == 0
          and wob["orders"][0]["ticker"] == "AAA", str(wob))
    check("ctx: resting True for the SELL on AAA, False for the BBB buy",
          [s["resting"] for s in ctx["execution_scorecard"]] == [True, False],
          str([s["resting"] for s in ctx["execution_scorecard"]]))
    empty = pc.build(raw_book(), orders=STANDING, orders_raw=[])
    check("ctx: empty list read -> count 0, resting False", empty["working_orders"]["count"] == 0
          and [s["resting"] for s in empty["execution_scorecard"]] == [False, False])

    dec = [E("DEC-50", "2026-11-01", "AAA", "EXIT at 1")]
    ctx = pc.build(raw_book(), orders=STANDING, orders_raw=orders, decisions=dec)
    d = ctx["differs_from_last_decision"]
    check("ctx: differs_from_last_decision uses the snapshot date (11-01 -> 11-11 = 10 days)",
          len(d["items"]) == 1 and d["items"][0]["ticker"] == "AAA" and d["items"][0]["resting_sell"] is True
          and d["items"][0]["days_since_decision"] == 10, str(d["items"]))
    ctx = pc.build(raw_book(), decisions=dec)
    check("ctx: no orders read -> resting_sell None in differs",
          ctx["differs_from_last_decision"]["items"][0]["resting_sell"] is None)

    ctx = pc.build(raw_book(), orders=STANDING, orders_raw="not an orders result", decisions=dec)
    check("ctx: broken orders_raw -> error block, snapshot still builds",
          "error" in ctx["working_orders"] and "ValueError" in ctx["working_orders"]["error"]
          and ctx["n_positions"] == 2 and [s["resting"] for s in ctx["execution_scorecard"]] == [None, None]
          and ctx["differs_from_last_decision"]["items"][0]["resting_sell"] is None,
          str(ctx["working_orders"]))
    ctx = pc.build(raw_book(), decisions="not a list")
    check("ctx: broken decisions -> error, snapshot still builds",
          "error" in ctx["differs_from_last_decision"] and ctx["n_positions"] == 2,
          str(ctx["differs_from_last_decision"]))


# ---------------------------------------------------------------- 6. holdings_review.build
def test_holdings_review():
    def row(tk, w):
        return {"ticker": tk, "yahoo": tk, "currency": "USD", "qty": 1.0, "price_local": 10.0, "gbp": 100.0,
                "weight": w, "cluster": "ai", "asset_class": "equity"}
    book = {"as_of": "2026-11-11", "nav": 1000.0, "cash_pct": 0.2, "rows": [row("AAA", 0.3), row("BBB", 0.3),
                                                                             row("CCC", 0.2)]}
    ents = [E("DEC-60", "2026-11-01", "AAA", "EXIT at 1"), E("DEC-61", "2026-11-01", "BBB", "TRIM at 1"),
            E("DEC-62", "2026-11-01", "CCC", "HOLD at 1")]
    out = hr.build(book, ents)
    by = {h["ticker"]: h for h in out["holdings"]}
    check("hr: no working_orders block -> resting_sell None, count None",
          all(h["resting_sell"] is None for h in out["holdings"]) and out["summary"]["sell_open_resting"] is None
          and "SELL-OPEN" in by["AAA"]["flags"])
    book["working_orders"] = {"read": False, "note": "x", "count": None, "orders": None}
    out = hr.build(book, ents)
    check("hr: block not read -> None", out["summary"]["sell_open_resting"] is None
          and all(h["resting_sell"] is None for h in out["holdings"]))
    book["working_orders"] = {"read": True, "count": 2, "orders": [W("AAA", "SELL"), W("BBB", "BUY")]}
    out = hr.build(book, ents)
    by = {h["ticker"]: h for h in out["holdings"]}
    check("hr: resting SELL on AAA True, BBB (only a BUY rests) False, CCC (not SELL-OPEN) None",
          by["AAA"]["resting_sell"] is True and by["BBB"]["resting_sell"] is False
          and by["CCC"]["resting_sell"] is None, str({k: v["resting_sell"] for k, v in by.items()}))
    check("hr: sell_open_resting counts 1 of 2 SELL-OPEN lines", out["summary"]["sell_open_resting"] == 1
          and out["summary"]["flags"]["SELL-OPEN"]["n"] == 2, str(out["summary"]["flags"]["SELL-OPEN"]))
    check("hr: read_me mentions resting_sell", any("resting_sell" in s for s in out["read_me"]))
    check("hr: flag rules unchanged (TRIM on BBB still SELL-OPEN)", "SELL-OPEN" in by["BBB"]["flags"])


# ---------------------------------------------------------------- 7-9. privacy, git ignore, CLI
def test_privacy_ignore_cli():
    working = wo.parse_orders([O(71, "Sell 7351 AAA", side="SELL", rem="7351", total="7351",
                                 price="913.13", sec="Limit 913.13, GTC")])["working"]
    res = wo.reconcile(ROWS, ENTRIES, working, asof=ASOF)
    blob = json.dumps(res)
    check("privacy: no distinctive quantity or price in reconcile output",
          "7351" not in blob and "913.13" not in blob and "913" not in blob)
    check("privacy: no qty / price keys", all(k not in blob for k in
                                              ('"qty"', '"price"', '"limit_price"', '"total_qty"',
                                               '"remaining_qty"')))
    ctx = pc.build(raw_book(), orders=STANDING, orders_raw={"orders": [O(72, "Sell 2 AAA", side="SELL")]},
                   decisions=[E("DEC-80", "2026-11-01", "AAA", "EXIT at 1")])
    check("privacy: differs_from_last_decision carries no qty / price keys",
          all(k not in json.dumps(ctx["differs_from_last_decision"]) for k in
              ('"qty"', '"price"', '"limit_price"', '"total_qty"', '"remaining_qty"')))

    p = subprocess.run(["git", "check-ignore", "theses/2099-01-01-X/ibkr_orders.json"], cwd=ROOT,
                       capture_output=True, text=True)
    check("gitignore: theses/**/ibkr_orders.json is ignored", p.returncode == 0, p.stdout + p.stderr)

    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "portfolio_context.py")], cwd=ROOT,
                       capture_output=True, text=True, encoding="utf-8", env=env)
    check("cli: no args -> non-zero exit, usage, no traceback", p.returncode != 0 and "usage" in p.stderr.lower()
          and "Traceback" not in p.stderr + p.stdout, f"rc={p.returncode} {p.stderr[:120]}")


def main():
    for t in (test_parse, test_reconcile, test_context, test_holdings_review, test_privacy_ignore_cli):
        t()
    print(f"\n{'FAILED: ' + ', '.join(FAILURES) if FAILURES else 'all ok'}")
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
