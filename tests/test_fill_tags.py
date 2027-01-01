"""Offline tests for tools/fill_tags.py (every broker order tagged to its governing decision or off-committee).

Fixtures are built in code with invented tickers, DEC ids and small numbers; no network, no broker. Expected
values are hand-computed in the comments. Run: python tests/test_fill_tags.py
"""
import json
import os
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import fill_tags as ft  # noqa: E402

FAILURES = []
DASH = "—"


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def E(i, date, tickers, stance):
    return {"id": i, "date": date, "tickers": tickers, "stance_raw": stance, "review_by": None,
            "outcome_raw": "open", "v2": {}}


# an unrelated early decision so that the first decision date is 2026-01-01
BASE = E("DEC-BASE", "2026-01-01", "ZZZ", "HOLD at 1")


def T(tid, sym, side, day, oid=None, pnl=0.0, ccy="USD", sec="STK", clock="10:00:00", net=7331.77):
    return {"trade_id": tid, "symbol": sym, "company_name": "x", "sec_type": sec, "currency": ccy, "side": side,
            "size": 37.0, "price": 913.13, "net_amount": net, "realized_pnl": pnl, "commission": 1.0,
            "order_id": oid or f"o{tid}", "trade_time": f"{day}T{clock}Z", "exchange": "X"}


def run(entries, trades, **kw):
    return ft.build([BASE] + entries, trades, **kw)


def one(res, ticker, side=None):
    rows = [o for o in res["orders"] if o["ticker"] == ticker and (side is None or o["side"] == side)]
    return rows[0] if rows else None


def main():
    # 1. tagged buy 3 days after a BUY decision
    r = run([E("DEC-1", "2026-03-01", "AAA", "BUY at 1")], [T("1", "AAA", "BUY", "2026-03-04")])
    o = one(r, "AAA")
    check("tagged buy", o["class"] == "tagged" and o["decision"] == "DEC-1" and o["days_since_decision"] == 3
          and o["stance"] == "BUY" and o["scope"] == "ticker", str(o))

    # 2. off-committee buy
    r = run([E("DEC-1", "2026-03-01", "AAA", "BUY at 1")], [T("1", "BBB", "BUY", "2026-03-04")])
    o = one(r, "BBB")
    check("off-committee buy", o["class"] == "off_committee" and o["decision"] is None
          and r["off_committee_by_ticker"] == [{"ticker": "BBB", "orders": 1}], str(o))

    # 3. window edge: 30 days tagged, 31 days off (2026-03-01 + 30 = 03-31)
    r = run([E("DEC-1", "2026-03-01", "AAA", "BUY at 1"), E("DEC-2", "2026-03-01", "BBB", "BUY at 1")],
            [T("1", "AAA", "BUY", "2026-03-31"), T("2", "BBB", "BUY", "2026-04-01")], window_days=30)
    check("window: day 30 tagged, day 31 off",
          one(r, "AAA")["class"] == "tagged" and one(r, "BBB")["class"] == "off_committee")

    # 4. against
    ents = [E("DEC-A", "2026-03-01", "AAA", "BUY at 1"), E("DEC-B", "2026-03-01", "BBB", "EXIT at 1"),
            E("DEC-C", "2026-03-01", "CCC", "PASS at 1"), E("DEC-D", "2026-03-01", "DDD", "WAIT-FOR <=90 at 1")]
    trs = [T("1", "AAA", "SELL", "2026-03-05"), T("2", "BBB", "BUY", "2026-03-05"),
           T("3", "CCC", "BUY", "2026-03-05"), T("4", "DDD", "BUY", "2026-03-05")]
    r = run(ents, trs)
    check("against: sell on BUY, buy on EXIT / PASS / untriggered WAIT-FOR",
          all(one(r, t)["class"] == "against" for t in ("AAA", "BBB", "CCC", "DDD"))
          and r["against_by_stance"] == {"BUY": 1, "EXIT": 1, "PASS": 1, "WAIT-FOR": 1}, str(r["against_by_stance"]))

    # 5. neutral and token forms
    ents = [E("DEC-E", "2026-03-01", "EEE", "HOLD at 1"), E("DEC-F", "2026-03-01", "FFF", "PASS at 1"),
            E("DEC-G", "2026-03-01", "GGG", "BUY-STAGED at 1"), E("DEC-H", "2026-03-01", "HHH", "DEPLOY-AND-PRUNE at 1")]
    trs = [T("1", "EEE", "BUY", "2026-03-05"), T("2", "FFF", "SELL", "2026-03-05"),
           T("3", "GGG", "BUY", "2026-03-05"), T("4", "HHH", "BUY", "2026-03-05")]
    r = run(ents, trs)
    check("neutral: buy on HOLD, sell on PASS, unknown token",
          one(r, "EEE")["class"] == "neutral" and one(r, "FFF")["class"] == "neutral"
          and one(r, "HHH")["class"] == "neutral")
    check("BUY-STAGED buy is tagged as a BUY", one(r, "GGG")["class"] == "tagged" and one(r, "GGG")["stance"] == "BUY")

    # 5b. the legacy log's coined stance words, on invented Stance lines, take the direction of the token they stand for
    #     (source: the ask to read them here as the scorer does). Each name gets one buy and one sell in the window.
    legacy = {   # ticker: (Stance line, token, class of the buy, class of the sell)
        "AAA": (f"TRIM-TO-CAP / DE-RISK {DASH} finish the second cut to the sector cap now",
                "TRIM", "against", "tagged"),
        "BBB": ("NEITHER / PASS on the pair · watch only", "PASS", "against", "neutral"),
        "CCC": ("**STAGED BUY** (nothing sent)", "BUY", "tagged", "against"),
        "DDD": (f"**STAGGER** {DASH} in three parts, conviction **5/10**, 3–9 months",
                "BUY", "tagged", "against"),
        "EEE": ("WAIT (nothing at this price; not a short)", "WAIT-FOR", "against", "neutral"),
    }
    r = run([E(f"DEC-{t}", "2026-03-01", t, v[0]) for t, v in legacy.items()],
            [T(f"{t}-{side}", t, side, "2026-03-05") for t in legacy for side in ("BUY", "SELL")])
    for t, (line, tok, buy, sell) in legacy.items():
        b, s = one(r, t, "BUY"), one(r, t, "SELL")
        check(f"legacy '{line[:16]}' read as {tok}: buy {buy}, sell {sell}",
              (b["stance"], b["class"], s["class"]) == (tok, buy, sell), str((b["stance"], b["class"], s["class"])))

    # 6. latest candidate governs: BUY 03-01 then EXIT 03-05, sell 03-10 -> tagged to the EXIT id
    r = run([E("DEC-1", "2026-03-01", "AAA", "BUY at 1"), E("DEC-2", "2026-03-05", "AAA", "EXIT at 1")],
            [T("1", "AAA", "SELL", "2026-03-10")])
    o = one(r, "AAA")
    check("latest decision governs", o["class"] == "tagged" and o["decision"] == "DEC-2"
          and o["days_since_decision"] == 5, str(o))
    r = run([E("DEC-1", "2026-03-01", "AAA", "BUY at 1"), E("DEC-2", "2026-03-01", "AAA", "EXIT at 1")],
            [T("1", "AAA", "SELL", "2026-03-01")])
    check("same-day decision counts; ties go to the greatest id", one(r, "AAA")["decision"] == "DEC-2"
          and one(r, "AAA")["days_since_decision"] == 0)

    # 7. book-level DE-RISK naming two legs (upper case); lower-case words are not legs
    book = E("DEC-BK", "2026-03-01", "BOOK", "DE-RISK: cut AAA and BBB, keep the rest")
    r = run([book], [T("1", "AAA", "SELL", "2026-03-05"), T("2", "BBB", "SELL", "2026-03-06"),
                     T("3", "CCC", "SELL", "2026-03-07")])
    check("book entry: named leg tagged with scope book",
          one(r, "AAA")["class"] == "tagged" and one(r, "AAA")["scope"] == "book"
          and one(r, "BBB")["decision"] == "DEC-BK", str(one(r, "AAA")))
    check("book entry: unnamed ticker is off-committee", one(r, "CCC")["class"] == "off_committee")
    r = run([book], [T("1", "AAA", "BUY", "2026-03-05")])
    check("book entry: buy of a named leg is against", one(r, "AAA")["class"] == "against")

    # 7a. inside a book-level call a line takes the last action word before it: AAA exit, BBB + CCC trim,
    #     DDD and EEE hold, FFF (after "exit" in lower case) sell again
    known = {"AAA", "BBB", "CCC", "DDD", "EEE", "FFF"}
    txt = "DE-RISK: EXIT AAA, TRIM BBB 4-of-7 + CCC 10; HOLD DDD/EEE; zero adds; then exit FFF"
    got = ft.book_leg_dirs("BOOK", txt, known, "sell")
    check("book_leg_dirs: sell and hold words set each leg's direction",
          got == {"AAA": "sell", "BBB": "sell", "CCC": "sell", "DDD": "hold", "EEE": "hold", "FFF": "sell"},
          str(got))
    check("book_leg_dirs: no action word -> the default; lower-case symbol-like words are not legs",
          ft.book_leg_dirs("BOOK", "DE-RISK AAA and bbb", known, "sell") == {"AAA": "sell"}
          and ft.book_leg_dirs("BOOK", "REVIEW AAA", known, None) == {})
    # legs written in the Ticker(s) field, plural verbs, a buy list, and negated adds:
    #   field: exits AAA, BBB.L -> sell (suffix stripped); holds CCC -> hold; buys DDD -> buy
    #   stance: HALT-ADDS and "zero adds" do not turn EEE / FFF into buys; they keep the default (sell);
    #           AAA is already set by the field and is not overwritten by "ADD AAA"
    got = ft.book_leg_dirs("BOOK (exits AAA, BBB.L; holds CCC; buys DDD)",
                           "DE-RISK; HALT-ADDS; EEE at stop; zero new adds FFF; ADD AAA", known, "sell")
    check("book_leg_dirs: Ticker(s) field legs, buy words, negated adds, first mention wins",
          got == {"AAA": "sell", "BBB": "sell", "CCC": "hold", "DDD": "buy", "EEE": "sell", "FFF": "sell"},
          str(got))
    bk2 = E("DEC-BT", "2026-03-01", "BOOK (exits AAA; buys DDD)", "DEPLOY-AND-PRUNE per the table")
    r = run([bk2], [T("1", "AAA", "SELL", "2026-03-05"), T("2", "DDD", "BUY", "2026-03-05"),
                    T("3", "DDD", "SELL", "2026-03-09")])
    check("book entry with a non-directional stance: legs with their own action word still govern",
          one(r, "AAA")["class"] == "tagged" and one(r, "DDD", "BUY")["class"] == "tagged"
          and one(r, "DDD", "SELL")["class"] == "against" and one(r, "AAA")["scope"] == "book",
          str(one(r, "DDD", "SELL")))
    bk = E("DEC-BH", "2026-03-01", "BOOK", txt)
    r = run([bk], [T("1", "DDD", "SELL", "2026-03-05"), T("2", "EEE", "BUY", "2026-03-05"),
                   T("3", "CCC", "SELL", "2026-03-05"), T("4", "FFF", "BUY", "2026-03-05")])
    check("book entry: selling a HOLD leg is against, buying one is neutral",
          one(r, "DDD")["class"] == "against" and one(r, "EEE")["class"] == "neutral"
          and one(r, "CCC")["class"] == "tagged" and one(r, "FFF")["class"] == "against", str(one(r, "DDD")))

    # 7b. a decision naming several tickers governs each of them; text after a qualifier does not count
    check("entry_tickers: list, alias pair, qualifiers cut, lower-case prose ignored",
          ft.entry_tickers("AAA, BBB.L / CCC") == ["AAA", "BBB.L", "CCC"]
          and ft.entry_tickers("AAA (note BBB); peers CCC DDD") == ["AAA"]
          and ft.entry_tickers("screen = AAA BBB") == []
          and ft.entry_tickers(f"AAA {DASH} basket also BBB") == ["AAA"]
          and ft.entry_tickers("AAA and be") == ["AAA"] and ft.entry_tickers("") == [])
    check("entry_tickers: 'LABEL - tickers' reads the tickers; long or hyphenated words are labels",
          ft.entry_tickers(f"AI-INFRA CLUSTER {DASH} AAA, BBB, CCC.L (note)") == ["AAA", "BBB", "CCC.L"]
          and ft.entry_tickers("BRK-B, BTC-USD, GOOGL") == ["BRK-B", "BTC-USD", "GOOGL"]
          and ft.entry_tickers("SLEEVE") == [])
    check("_keys: exchange suffix stripped, numeric leading zeros dropped",
          ft._keys("TURU.L") == {"TURU.L", "TURU"} and ft._keys("0883.HK") == {"0883.HK", "0883", "883"}
          and ft._keys("AAA") == {"AAA"})
    multi = E("DEC-M", "2026-03-01", "AAA, BBB.L; peers CCC", "TRIM at 1")
    r = run([multi], [T("1", "AAA", "SELL", "2026-03-05"), T("2", "BBB", "SELL", "2026-03-05"),
                      T("3", "CCC", "SELL", "2026-03-05"), T("4", "BBB", "BUY", "2026-03-06")])
    check("multi-ticker decision: each named ticker tagged with scope multi; a peer is not governed",
          one(r, "AAA")["class"] == "tagged" and one(r, "AAA")["scope"] == "multi"
          and one(r, "BBB", "SELL")["decision"] == "DEC-M" and one(r, "BBB", "BUY")["class"] == "against"
          and one(r, "CCC")["class"] == "off_committee", str(one(r, "BBB", "SELL")))
    # BASE (ZZZ) and nothing else is single-ticker here: ticker 1, multi 1, book 0, none 0
    check("coverage counts decisions by match kind",
          r["coverage"]["decisions_by_match"] == {"ticker": 1, "multi": 1, "book": 0, "none": 0},
          str(r["coverage"]["decisions_by_match"]))
    r = run([E("DEC-S", "2026-03-01", "screen = AAA BBB", "PASS at 1"),
             E("DEC-K", "2026-03-01", "BOOK", "HOLD the book")], [T("1", "AAA", "BUY", "2026-03-05")])
    check("a screen-only field and a non-sell book entry govern nothing",
          one(r, "AAA")["class"] == "off_committee"
          and r["coverage"]["decisions_by_match"] == {"ticker": 1, "multi": 0, "book": 0, "none": 2},
          str(r["coverage"]["decisions_by_match"]))

    # 8. WAIT-FOR with a Trigger line and an injected closes_fn (same entry shape as test_ledgers)
    tmp = tempfile.mkdtemp()
    log = os.path.join(tmp, "L.md")
    with open(log, "w", encoding="utf-8") as fh:
        fh.write("# log\n\n" + f"### DEC-005 {DASH} 2026-03-10 {DASH} T (thesis)\n- Ticker(s): TTT\n"
                 "- Stance: WAIT-FOR <=90 at 1\n- Review-by: 2026-12-01\n- Trigger: TTT close <= 90 USD -> BUY\n"
                 "- Outcome: open\n- Link: theses/x/\n\n")
    wait = ft.load_entries(log, os.path.join(tmp, "nodir"))
    closes = pd.Series([95.0, 95.0, 88.0], index=pd.to_datetime(["2026-03-10", "2026-03-19", "2026-03-20"]))
    trs = [T("1", "TTT", "BUY", "2026-03-25")]
    r = ft.build(wait, trs, closes_fn=lambda tk, st: closes)
    o = one(r, "TTT")
    check("WAIT-FOR fired: buy tagged with trigger_fired", o["class"] == "tagged" and o.get("trigger_fired") is True
          and o["decision"] == "DEC-005", str(o))
    r = ft.build(wait, trs)
    o = one(r, "TTT")
    check("WAIT-FOR without closes_fn: buy is against", o["class"] == "against" and "trigger_fired" not in o, str(o))
    r = ft.build(wait, [T("1", "TTT", "BUY", "2026-05-15")], closes_fn=lambda tk, st: closes)
    check("WAIT-FOR fired but past fire+window and entry+window: off-committee",
          one(r, "TTT")["class"] == "off_committee")
    r = ft.build(wait, trs, closes_fn=lambda tk, st: 1 / 0)
    check("closes_fn failure falls back to the no-prices rule", one(r, "TTT")["class"] == "against"
          and any("unavailable" in g for g in r["gaps"]), str(r["gaps"]))

    # 9. re-buy after a loss
    trs = [T("1", "RRR", "SELL", "2026-03-01", pnl=-417.19), T("2", "RRR", "BUY", "2026-03-11"),
           T("3", "SSS", "SELL", "2026-03-01", pnl=-417.19), T("4", "SSS", "BUY", "2026-04-01"),
           T("5", "PPP", "SELL", "2026-03-01", pnl=417.19), T("6", "PPP", "BUY", "2026-03-05"),
           T("7", "QQQ", "BUY", "2026-03-01", clock="09:00:00"),
           T("8", "QQQ", "SELL", "2026-03-01", pnl=-417.19, clock="15:00:00")]
    r = run([], trs, rebuy_days=30)
    o = one(r, "RRR", "BUY")
    check("re-buy: 10 days after a loss exit", o["rebuy_after_loss"] is True and o["days_since_loss_exit"] == 10, str(o))
    check("re-buy: 31 days later not flagged", one(r, "SSS", "BUY")["rebuy_after_loss"] is False)
    check("re-buy: profitable sell not flagged", one(r, "PPP", "BUY")["rebuy_after_loss"] is False)
    check("re-buy: same-day buy before the losing sell not flagged", one(r, "QQQ", "BUY")["rebuy_after_loss"] is False)
    check("re-buy: sells carry no rebuy fields", "rebuy_after_loss" not in one(r, "RRR", "SELL"))
    rb = r["rebuy_after_loss"]
    check("re-buy summary", rb["buy_orders"] == 4 and rb["count"] == 1 and rb["pct_of_buy_orders"] == 25.0
          and rb["by_class"] == {"off_committee": 1}, str(rb))
    # lookback may predate the first decision date
    r = ft.build([E("DEC-1", "2026-03-05", "ZZZ", "HOLD at 1")],
                 [T("1", "RRR", "SELL", "2026-03-01", pnl=-1.0), T("2", "RRR", "BUY", "2026-03-06")])
    check("re-buy: loss sell before first decision still counts",
          one(r, "RRR", "BUY")["rebuy_after_loss"] is True and one(r, "RRR", "SELL")["class"] == "before_first_decision")

    # 10. multi-fill order; CASH and BOND ignored
    trs = [T("1", "AAA", "BUY", "2026-03-04", oid="O1", clock="10:00:00"),
           T("2", "AAA", "BUY", "2026-03-04", oid="O1", clock="10:00:05"),
           T("3", "AAA", "BUY", "2026-03-04", oid="O1", clock="10:00:09"),
           T("4", "GBP", "BUY", "2026-03-04", sec="CASH"), T("5", "UKT", "BUY", "2026-03-04", sec="BOND")]
    r = run([E("DEC-1", "2026-03-01", "AAA", "BUY at 1")], trs)
    check("multi-fill order counted once; CASH/BOND ignored", r["orders_total"] == 1
          and r["orders"][0]["n_fills"] == 3 and r["counts"]["tagged"] == 1, str(r["orders_total"]))

    # 11. before the first decision
    r = ft.build([E("DEC-1", "2026-03-10", "AAA", "BUY at 1")],
                 [T("1", "BBB", "BUY", "2026-03-05"), T("2", "AAA", "BUY", "2026-03-12")])
    check("before first decision excluded from rates", one(r, "BBB")["class"] == "before_first_decision"
          and r["counts"]["before_first_decision"] == 1 and r["orders_in_scope"] == 1
          and r["rates_in_scope"]["tagged"] == 1.0 and r["rates_in_scope"]["off_committee"] == 0.0
          and r["coverage"]["first_decision_date"] == "2026-03-10", str(r["rates_in_scope"]))
    r = ft.build([], [T("1", "BBB", "BUY", "2026-03-05")])
    check("no entries: all before_first_decision, gap says so", r["counts"]["before_first_decision"] == 1
          and r["orders_in_scope"] == 0 and r["rates_in_scope"]["tagged"] is None
          and any("no decision" in g for g in r["gaps"]), str(r["gaps"]))

    # 12. orders per week. 2026-03-02 is a Monday (ISO W10).
    #   W10: buys 03-03 AAA, 03-04 BBB, 03-05 AAA (3 buys, 2 names), sell 03-06 CCC; W11 empty;
    #   W12: buy 03-17 DDD; W13: buys 03-24, 03-25 AAA (2 buys, 1 name). All off-committee (no entries on them).
    #   buys per week [3, 0, 1, 2]: mean 1.5, median 1.5, max 3; limit 2: one week over -> 25.0 %
    trs = [T("1", "AAA", "BUY", "2026-03-03"), T("2", "BBB", "BUY", "2026-03-04"), T("3", "AAA", "BUY", "2026-03-05"),
           T("4", "CCC", "SELL", "2026-03-06"), T("5", "DDD", "BUY", "2026-03-17"),
           T("6", "AAA", "BUY", "2026-03-24"), T("7", "AAA", "BUY", "2026-03-25")]
    r = run([], trs, buys_per_week_limit=2)
    wk = r["orders_per_week"]
    check("orders per week by hand", [w["week"] for w in wk["weeks"]] == ["2026-W10", "2026-W11", "2026-W12", "2026-W13"]
          and [w["buy_orders"] for w in wk["weeks"]] == [3, 0, 1, 2]
          and [w["sell_orders"] for w in wk["weeks"]] == [1, 0, 0, 0]
          and [w["names_bought"] for w in wk["weeks"]] == [2, 0, 1, 1]
          and [w["off_committee_orders"] for w in wk["weeks"]] == [4, 0, 1, 2], str(wk["weeks"]))
    s = wk["summary"]
    check("weekly summary and limit", s["weeks"] == 4 and s["buy_orders_mean"] == 1.5 and s["buy_orders_median"] == 1.5
          and s["buy_orders_max"] == 3 and s["limit"] == 2 and s["weeks_over_limit"] == 1
          and s["weeks_over_limit_pct"] == 25.0, str(s))
    r = run([], trs)
    check("no limit supplied", r["orders_per_week"]["summary"]["limit"] is None
          and "weeks_over_limit" not in r["orders_per_week"]["summary"]
          and any("No weekly buy limit" in m for m in r["read_me"]))

    # 13. turnover share: tagged USD 100 (x0.8 = 80), off GBP 50 (x1.0 = 50), against USD 50 (x0.8 = 40); total 170
    #     -> 80/170 = 47.1, 50/170 = 29.4, 40/170 = 23.5, neutral 0.0; sum 100.0
    ents = [E("DEC-1", "2026-03-01", "AAA", "BUY at 1"), E("DEC-2", "2026-03-01", "CCC", "BUY at 1")]
    trs = [T("1", "AAA", "BUY", "2026-03-04", net=-100.0), T("2", "BBB", "BUY", "2026-03-04", ccy="GBP", net=-50.0),
           T("3", "CCC", "SELL", "2026-03-04", net=50.0)]
    fx = {"USD": 0.8, "GBP": 1.0}
    r = run(ents, trs, fx_fn=lambda c: fx.get(c))
    sh = r["share_of_turnover_pct"]
    check("turnover share by hand", sh == {"tagged": 47.1, "against": 23.5, "neutral": 0.0, "off_committee": 29.4}
          and abs(sum(sh.values()) - 100.0) < 1e-9, str(sh))
    r = run(ents, trs)
    check("no fx_fn: share None plus gap", r["share_of_turnover_pct"] is None
          and any("no FX rates" in g for g in r["gaps"]), str(r["gaps"]))
    r = run(ents, trs, fx_fn=lambda c: None if c == "USD" else 1.0)
    check("missing currency: share None, gap names it", r["share_of_turnover_pct"] is None
          and any("USD" in g for g in r["gaps"]), str(r["gaps"]))

    # 14. privacy
    r = run(ents, trs, fx_fn=lambda c: fx.get(c))
    r2 = run([], [T("1", "RRR", "SELL", "2026-03-01", pnl=-417.19), T("2", "RRR", "BUY", "2026-03-11")])
    banned = {"size", "price", "net_amount", "realized_pnl", "value", "_value", "_realized"}

    def keys(x):
        if isinstance(x, dict):
            for k, v in x.items():
                yield k
                yield from keys(v)
        elif isinstance(x, list):
            for v in x:
                yield from keys(v)
    for tag, res in (("a", r), ("b", r2)):
        raw = json.dumps(res)
        leaked = [s for s in ("7331.77", "913.13", "417.19", "37.0") if s in raw]
        bad = banned & set(keys(res))
        check(f"privacy {tag}: no amounts or banned keys", not leaked and not bad, f"{leaked} {bad}")
    check("privacy: no underscore fields on orders", not any(k.startswith("_") for k in keys(r2)))

    # 15. CLI
    tools = os.path.join(ROOT, "tools")
    p = subprocess.run([sys.executable, "fill_tags.py"], cwd=tools, capture_output=True, text=True)
    check("CLI: no args -> usage, non-zero, no traceback", p.returncode != 0 and "usage" in p.stderr.lower()
          and "Traceback" not in p.stderr + p.stdout, p.stderr[:80])
    os.makedirs(os.path.join(tmp, "decisions"), exist_ok=True)
    tf = os.path.join(tmp, "t.json")
    with open(tf, "w", encoding="utf-8") as fh:
        json.dump({"trades": [T("1", "AAA", "BUY", "2026-03-04")]}, fh)
    log2 = os.path.join(tmp, "DL.md")
    with open(log2, "w", encoding="utf-8") as fh:
        fh.write("# log\n\n" + f"### DEC-001 {DASH} 2026-03-01 {DASH} T (thesis)\n- Ticker(s): AAA\n"
                 "- Stance: BUY at 1\n- Outcome: open\n- Link: theses/x/\n\n")
    out = os.path.join(tmp, "out")
    p = subprocess.run([sys.executable, "fill_tags.py", "--trades", tf, "--decisions", os.path.join(tmp, "decisions"),
                        "--log", log2, "--asof", "2026-03-10", "--out-dir", out], cwd=tools,
                       capture_output=True, text=True)
    path = os.path.join(out, "fill_tags-2026-03-10.json")
    ok = p.returncode == 0 and os.path.isfile(path)
    data = json.load(open(path, encoding="utf-8")) if ok else {}
    check("CLI: run writes fill_tags-<asof>.json", ok and data["counts"]["tagged"] == 1
          and data["coverage"]["files"] == 1 and data["asof"] == "2026-03-10", p.stderr[:120])
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall fill_tags tests passed")
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
