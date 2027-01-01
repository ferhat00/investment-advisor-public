"""Offline tests for tools/decision_ledger.py (per-decision profit in bps of NAV, size weighted).

Fixtures are built in code with invented tickers (real ones where the Yahoo code map is read) and small round
numbers; expected values are worked out in the comments, never taken from the tool. Source of the intent: the
owner's ask for a per-decision ledger in bps of NAV, weighted by actual size, with hit rate and payoff ratio and no
amounts written to audits/; and the follow-up ask to rebuild the opening buys behind sells with no recorded buy and
to handle splits in FIFO; the ask to count UK and Hong Kong stamp duty in buy cost; the ask to read the split
history of traded lines whose stored Yahoo code does not answer; the ask to explain the sell the broker priced
at the average cost of the shares held while the open position still carried the oldest-lot cost; and the ask to
record the French, Italian and Spanish transaction taxes; and the ask to grade followed sells inside the
hit rate, orders against a call in their own table, and a buy after a fired WAIT-FOR when closes are passed.
Run: python tests/test_decision_ledger.py
"""
import json
import os
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import decision_ledger as dl  # noqa: E402

from served_prices import quoted  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def E(i, date, tickers, stance):
    return {"id": i, "date": date, "tickers": tickers, "stance_raw": stance, "review_by": None,
            "outcome_raw": "open", "v2": {}}


def F(tid, sym, side, day, size, net_gbp, pnl_gbp=0.0, commission=0.0):
    return {"trade_id": tid, "trade_time": f"{day}T10:00:00Z", "order_id": f"o{tid}", "symbol": sym,
            "sec_type": "STK", "side": side, "size": size, "net_gbp": net_gbp, "net_amount": net_gbp,
            "commission": commission, "realized_pnl": pnl_gbp, "realized_pnl_gbp": pnl_gbp, "currency": "GBP"}


ENTRIES = [E("DEC-A", "2026-01-05", "AAA", "BUY at 100"), E("DEC-B", "2026-01-05", "BBB", "BUY at 200")]
TRADES = pd.DataFrame([
    F(1, "AAA", "BUY", "2026-01-06", 10, 1000),     # 100 per share
    F(2, "AAA", "SELL", "2026-01-20", 4, 480),      # 120 per share: 4 * 20 = 80 GBP realised
    F(3, "BBB", "BUY", "2026-01-06", 5, 1000),      # 200 per share
    F(4, "BBB", "SELL", "2026-01-20", 5, 750),      # 150 per share: 5 * -50 = -250 GBP
    F(5, "CCC", "BUY", "2026-01-07", 1, 50),        # no decision names CCC
    F(6, "DDD", "SELL", "2026-01-10", 2, 300, 30),  # no recorded buy: broker's 30 GBP
])
NAV = pd.DataFrame({"date": ["2026-01-01", "2026-01-31"], "nav_gbp": [100000.0, 100000.0]})
# 6 AAA left, marked at 110 per share: 6 * (110 - 100) = 60 GBP
POS = pd.DataFrame([{"date": "2026-01-31", "symbol": "AAA", "qty": 6.0, "value_gbp": 660.0}])


def opening_lots():
    """Shares held before the first recorded fill sit at the front of FIFO, as the broker matches them."""
    entries = [E("DEC-E", "2026-02-02", "EEE", "BUY at 100")]
    trades = pd.DataFrame([
        # EEE: 5 shares held before the history; the broker says they cost 70 each
        F(11, "EEE", "SELL", "2026-01-15", 3, 330, pnl_gbp=120),                # 3 * (110 - 70) = 120
        F(12, "EEE", "BUY", "2026-02-03", 4, 400, commission=2),                # DEC-E lot: 402 / 4 = 100.5
        # proceeds 478 / 4 = 119.5: 2 opening shares, 2 * (119.5 - 70) = 99, then 2 of DEC-E's, 2 * 19 = 38
        F(13, "EEE", "SELL", "2026-02-20", 4, 480, pnl_gbp=137, commission=2),
        # HHH: 10 * (109.9 - 100.1) = 98 with commission on both sides, as the broker says
        F(14, "HHH", "BUY", "2026-01-20", 10, 1000, commission=1),
        F(15, "HHH", "SELL", "2026-01-25", 10, 1100, pnl_gbp=98, commission=1),
        # JJJ: 10 * 10 = 100 by the fills, 95 by the broker (a cost trades.csv does not carry)
        F(16, "JJJ", "BUY", "2026-01-20", 10, 1000),
        F(17, "JJJ", "SELL", "2026-01-25", 10, 1100, pnl_gbp=95),
        # GGG: 7 held before the history, 2 sold, 5 still held at an unknown cost
        F(18, "GGG", "SELL", "2026-01-16", 2, 100, pnl_gbp=10),
    ])
    nav = pd.DataFrame({"date": ["2026-01-01", "2026-02-28"], "nav_gbp": [100000.0, 100000.0]})
    pos = pd.DataFrame([{"date": "2026-02-28", "symbol": "EEE", "qty": 2.0, "value_gbp": 260.0},   # 130 each
                        {"date": "2026-02-28", "symbol": "GGG", "qty": 5.0, "value_gbp": 300.0}])
    res = dl.build(entries, trades, nav, pos, splits={})
    dec = {r["decision"]: r for r in res["decisions"]}
    b = {r["bucket"]: r for r in res["buckets"]}
    # 38 / 100000 * 1e4 = 3.8 bps; the 2 shares left are DEC-E's: 2 * (130 - 100.5) = 59 -> 5.9 bps
    check("opening shares are sold first: DEC-E realised 3.8 bps", dec["DEC-E"]["realised_bps"] == 3.8, str(dec["DEC-E"]))
    check("DEC-E keeps 2 shares open, 5.9 bps", dec["DEC-E"]["unrealised_bps"] == 5.9 and dec["DEC-E"]["lots_open"] == 1)
    # 120 + (137 - 38) + 10 = 229 -> 22.9 bps over 3 sells; GGG's 5 shares are open and unmarked
    check("pre_history takes the broker P&L less the recorded lots' part", b["pre_history"]["realised_bps"] == 22.9
          and b["pre_history"]["lots_closed"] == 3 and b["pre_history"]["unrealised_bps"] == 0.0, str(b["pre_history"]))
    ph = res["pre_history"]
    check("pre_history block: 2 symbols, 3 sells, GGG still held, before DEC-E",
          ph == {"history_starts": "2026-01-15", "first_decision": "2026-02-02", "symbols": 2, "sells": 3,
                 "still_held": ["GGG"], "predates_first_decision": True}, str(ph))
    check("held opening shares are named in gaps", any("left unmarked: GGG" in g for g in res["gaps"]), str(res["gaps"]))
    check("no quantity disagreement once opening lots exist", not any("disagree on quantity" in g for g in res["gaps"]))
    bc = res["broker_check"]
    check("broker check: HHH agrees, JJJ does not", bc["sell_orders_checked"] == 2 and bc["agree"] == 1
          and bc["disagree"] == [{"date": "2026-01-25", "ticker": "JJJ"}], str(bc))
    # ledger 229 + 38 + 98 + 100 = 465 -> 46.5; broker 120 + 137 + 98 + 95 + 10 = 460 -> 46.0
    check("book realised beside the broker's", bc["realised_bps"] == 46.5 and bc["broker_realised_bps"] == 46.0, str(bc))
    return res


def transfer_taxed():
    """Stamp duty recorded on a buy is part of the lot's cost, as it is in the broker's realised P&L (source: the
    broker check's UK and Hong Kong disagreements, each the duty trades.csv did not carry)."""
    entries = [E("DEC-L", "2026-04-01", "LLL", "BUY at 100")]
    trades = pd.DataFrame([dict(F(41, "LLL", "BUY", "2026-04-02", 10, 1000), transfer_tax=5.0),   # 1005 / 10 = 100.5
                           # 10 * (110 - 100.5) = 95, as the broker says; without the duty the ledger would say 100
                           dict(F(42, "LLL", "SELL", "2026-04-20", 10, 1100, pnl_gbp=95), transfer_tax=0.0)])
    nav = pd.DataFrame({"date": ["2026-04-01"], "nav_gbp": [100000.0]})
    pos = pd.DataFrame(columns=["date", "symbol", "qty", "value_gbp"])
    res = dl.build(entries, trades, nav, pos, asof="2026-04-30", splits={})
    dec = {r["decision"]: r for r in res["decisions"]}
    # 95 / 100000 * 1e4 = 9.5 bps
    check("transfer tax: DEC-L realised 9.5 bps", dec["DEC-L"]["realised_bps"] == 9.5, str(dec["DEC-L"]))
    bc = res["broker_check"]
    check("transfer tax: the sell agrees with the broker", bc["agree"] == 1 and bc["disagree"] == [], str(bc))
    check("transfer tax: no gap once every fill records it", not any("transfer tax" in g for g in res["gaps"]),
          str(res["gaps"]))
    return res


def taxed_apart():
    """A French transaction tax recorded on a buy is part of the lot's cost, but the broker charges it apart from the
    trade and leaves it out of its realised P&L and the position's average cost (source: the ask to record the
    French, Italian and Spanish taxes; IBKR's FAQ "Is transaction tax included in the cost basis?"), so the broker
    check, pre_history and the average-cost check leave it out."""
    def eu(tid, sym, side, day, size, net, pnl=0.0, tax=0.0):
        return dict(F(tid, sym, side, day, size, net, pnl_gbp=pnl), currency="EUR", exchange="SBF",
                    company_name="EXAMPLE ELECTRIC SE", transfer_tax=tax)
    entries = [E(f"DEC-{s}", "2026-05-01", s * 3, "BUY at 100") for s in "PQR"]
    trades = pd.DataFrame([
        eu(61, "PPP", "BUY", "2026-05-04", 10, 1000, tax=4.0),         # 1004 / 10 = 100.4 per share
        # 10 * (110 - 100.4) = 96 to DEC-P; the broker says 100, the tax not in it
        eu(62, "PPP", "SELL", "2026-05-20", 10, 1100, pnl=100),
        eu(63, "QQQ", "BUY", "2026-05-04", 10, 1000, tax=4.0),         # 100.4 per share, 100 by the broker
        # 12 sold, 2 of them held before the history: the broker's 140 is 2 * (110 - 90) + 10 * (110 - 100)
        eu(64, "QQQ", "SELL", "2026-05-20", 12, 1320, pnl=140),
        # RRR: 2 at 100 and 2 at 40, taxed 0.4%; 2 sold at 50, which the broker prices at the average of the 4
        # without the tax, 2 * (50 - 70) = -40. FIFO closes the 100s: 2 * (50 - 100.4) = -100.8
        eu(65, "RRR", "BUY", "2026-05-04", 2, 200, tax=0.8),
        eu(66, "RRR", "BUY", "2026-05-05", 2, 80, tax=0.32),
        eu(67, "RRR", "SELL", "2026-05-20", 2, 100, pnl=-40),
    ])
    nav = pd.DataFrame({"date": ["2026-05-01"], "nav_gbp": [100000.0]})
    # the broker's average cost of the 2 left is 40, the FIFO remainder without the tax
    pos = pd.DataFrame([{"date": "2026-05-31", "symbol": "RRR", "qty": 2.0, "value_gbp": 100.0, "avg_price": 40.0}])
    res = dl.build(entries, trades, nav, pos, asof="2026-05-31", splits={})
    dec = {r["decision"]: r for r in res["decisions"]}
    # 96 / 100000 * 1e4 = 9.6 bps each
    check("taxed apart: the tax is in DEC-P's cost, 9.6 bps", dec["DEC-P"]["realised_bps"] == 9.6, str(dec["DEC-P"]))
    check("taxed apart: DEC-Q's recorded lot also 9.6 bps", dec["DEC-Q"]["realised_bps"] == 9.6, str(dec["DEC-Q"]))
    bc = res["broker_check"]
    check("taxed apart: PPP's sell agrees with the broker, RRR's is priced at average cost",
          bc["sell_orders_checked"] == 2 and bc["agree"] == 1 and bc["disagree"] == []
          and bc["average_cost"] == [{"date": "2026-05-20", "ticker": "RRR"}], str(bc))
    # 140 - 10 * (110 - 100) = 40 -> 4.0 bps; with the tax counted it would take 44
    b = {r["bucket"]: r for r in res["buckets"]}
    check("taxed apart: pre_history takes 4.0 bps, not the tax", b["pre_history"]["realised_bps"] == 4.0,
          str(b["pre_history"]))
    # ledger 96 + 96 + 40 - 100.8 = 131.2 -> 13.1; broker 100 + 140 - 40 = 200 -> 20.0
    check("taxed apart: book realised beside the broker's", bc["realised_bps"] == 13.1
          and bc["broker_realised_bps"] == 20.0, str(bc))
    return res


def split_carried():
    """A lot held across a 2-for-1 split closes against the doubled quantity at half the cost."""
    entries = [E("DEC-F", "2026-03-02", "FFF", "BUY at 100")]
    trades = pd.DataFrame([F(21, "FFF", "BUY", "2026-03-03", 10, 1000),        # 100 a share, 50 after the split
                           F(22, "FFF", "SELL", "2026-03-20", 20, 1200, pnl_gbp=200)])   # 20 * (60 - 50) = 200
    nav = pd.DataFrame({"date": ["2026-03-01"], "nav_gbp": [100000.0]})
    pos = pd.DataFrame(columns=["date", "symbol", "qty", "value_gbp"])
    res = dl.build(entries, trades, nav, pos, asof="2026-03-31", splits={"FFF": [("2026-03-10", 2.0)]})
    dec = {r["decision"]: r for r in res["decisions"]}
    check("split: DEC-F realised 20 bps, closed", dec["DEC-F"]["realised_bps"] == 20.0 and dec["DEC-F"]["lots_open"] == 0,
          str(dec["DEC-F"]))
    check("split: nothing goes to pre_history", "pre_history" not in {r["bucket"] for r in res["buckets"]})
    check("split listed as applied", res["splits"]["applied"] == [{"ticker": "FFF", "date": "2026-03-10", "ratio": 2.0}],
          str(res["splits"]))
    return res


def split_lookup():
    """Symbols whose split history cannot be read are reported, not taken as unsplit in silence."""
    trades = pd.DataFrame([dict(F(31, "KKK", "BUY", "2026-01-05", 1, 10), yahoo="KKK.L"),
                           dict(F(32, "MMM", "BUY", "2026-01-05", 1, 10), yahoo="MMM"),
                           # one share class bought on two venues: its split must count once
                           dict(F(33, "NNN", "BUY", "2026-01-06", 1, 10), yahoo="NNN.AS"),
                           dict(F(34, "NNN", "BUY", "2026-01-07", 1, 10), yahoo="NNN.DE")])
    asked = []

    def fetch(yahoo, start):
        asked.append((yahoo, start))
        if yahoo == "MMM":
            raise ValueError("no split history")
        return [("2026-02-02", 3.0)]
    events, missed = dl.read_splits(trades, fetch)
    check("split lookup keys by trades.csv symbol and names the unread one",
          events == {"KKK": [("2026-02-02", 3.0)], "NNN": [("2026-02-02", 3.0)]} and missed == ["MMM"],
          f"{events} {missed}")
    check("split lookup asks Yahoo's symbol from the first fill, one venue per symbol",
          sorted(asked) == [("KKK.L", "2026-01-05"), ("MMM", "2026-01-05"), ("NNN.AS", "2026-01-05")], str(asked))


def stale_codes():
    """trades.csv keeps the Yahoo code a fill got when stored, and the book's history holds these: a USD London ETF
    under its bare code, and a stock under codes for its two venues, which Yahoo lists as CSG.AS. Dates and sizes
    are invented. The stand-in answers as Yahoo did on 2026-12-31: only the London and Amsterdam codes."""
    trades = pd.DataFrame([dict(F(41, "HMCD", "BUY", "2026-01-05", 1, 10), yahoo="HMCD"),
                           dict(F(42, "CSG1", "BUY", "2026-01-05", 1, 10), yahoo="CSG1.AS"),
                           dict(F(43, "CSG1", "BUY", "2026-01-06", 1, 10), yahoo="CSG1.DE")])
    asked = []

    def fetch(yahoo, start):
        asked.append(yahoo)
        if yahoo not in ("HMCD.L", "CSG.AS"):
            raise ValueError(f"no split history for {yahoo}")
        return []
    events, missed = dl.read_splits(trades, fetch)
    check("stale stored codes: both lines read, none missed", events == {"CSG1": [], "HMCD": []} and missed == [],
          f"{events} {missed}")
    check("stale stored codes: the current map's code is asked first", asked == ["CSG.AS", "HMCD.L"], str(asked))


def average_cost_fill():
    """A sell the broker priced at the average of the shares held is not an unexplained gap, and the oldest lots
    still take the result, when the open position's average cost is that FIFO remainder (source: the sell the
    broker check could not explain, whose figure matched the average of the shares held while the position's
    average cost matched the oldest-lot remainder).
    2 shares at 100, then 2 at 40. Sell 2 for 50 each: FIFO closes the 100s, 2 * (50 - 100) = -100; the average
    of the 4 is 70, so 2 * (50 - 70) = -40, which is what the broker reports. 2 shares left at 40, marked at 50:
    2 * 10 = 20. On NAV 100000 that is -10.0 and 2.0 bps."""
    entries = [E("DEC-OLD", "2026-05-01", "OLD", "BUY at 100"), E("DEC-NEW", "2026-05-10", "OLD", "BUY at 40")]
    trades = pd.DataFrame([
        F(51, "OLD", "BUY", "2026-05-02", 2, 200),
        F(52, "OLD", "BUY", "2026-05-11", 2, 80),
        F(53, "OLD", "SELL", "2026-05-20", 2, 100, pnl_gbp=-40),
    ])
    nav = pd.DataFrame({"date": ["2026-05-01"], "nav_gbp": [100000.0]})
    pos = pd.DataFrame([{"date": "2026-05-31", "symbol": "OLD", "qty": 2.0, "value_gbp": 100.0, "avg_price": 40.0}])
    res = dl.build(entries, trades, nav, pos, asof="2026-05-31", splits={})
    dec = {r["decision"]: r for r in res["decisions"]}
    check("average-cost fill: the oldest decision keeps the FIFO loss, -10 bps",
          dec["DEC-OLD"]["realised_bps"] == -10.0 and dec["DEC-OLD"]["lots_closed"] == 1, str(dec["DEC-OLD"]))
    check("average-cost fill: the later lot stays open, 2 bps", dec["DEC-NEW"]["unrealised_bps"] == 2.0
          and dec["DEC-NEW"]["lots_open"] == 1 and dec["DEC-NEW"]["realised_bps"] == 0.0, str(dec["DEC-NEW"]))
    bc = res["broker_check"]
    check("average-cost fill: listed apart, not an unexplained disagreement",
          bc["sell_orders_checked"] == 1 and bc["agree"] == 0 and bc["disagree"] == []
          and bc["average_cost"] == [{"date": "2026-05-20", "ticker": "OLD"}], str(bc))
    check("average-cost fill: no missing-cost gap", not any("disagree with the" in g for g in res["gaps"]),
          str(res["gaps"]))
    # The same fills, but the position still carries 70: the sale really closed at average cost, so it stays a gap.
    blended = pos.assign(avg_price=70.0)
    bad = dl.build(entries, trades, nav, blended, asof="2026-05-31", splits={})
    check("average-cost lots: a position that is not the FIFO remainder stays a disagreement",
          bad["broker_check"]["disagree"] == [{"date": "2026-05-20", "ticker": "OLD"}]
          and bad["broker_check"]["average_cost"] == []
          and {r["decision"]: r["realised_bps"] for r in bad["decisions"]}["DEC-OLD"] == -10.0,
          str(bad["broker_check"]))
    return res


def _series(points):
    return pd.Series({pd.Timestamp(d): v for d, v in points.items()})


def followed_sells():
    """A followed sell is marked on its decision, at the call's horizon and at least 30 days after the sale,
    and that mark sits beside any buy lots so the decision is counted once (source: the ask to grade sell
    calls that were followed, inside the hit rate).

    NAV is 100000. Prices are pounds per share, injected. A 2-for-1 split after the mark date restates the
    proceeds onto today's shares. The injected close is already on that basis, as Yahoo's close is; dividing
    it by the split again prices half a share against today's proceeds.
    DEC-BOTH sold 10 SSS at 100 on 2026-06-05 and bought 10 TTT at 100, still held at 110. Horizon-days 90
    from 2026-06-01 is 2026-08-30, later than 30 days after the sale (2026-07-05). The close is 80 on the
    horizon and 40 on the 30-day date, so the mark is 10 * (100 - 80) / 100000 * 1e4 = 20 bps, not 60.
    The open TTT lot is 10 * (110 - 100) / 100000 * 1e4 = 10 bps. One row, total 30.
    DEC-FLOOR's Horizon-days 10 lands on 2026-06-11, before the 30-day floor. Close 70 then and 40 on
    2026-07-05: 10 * (100 - 40) / 100000 * 1e4 = 60 bps, not 30.
    DEC-REVIEW has no Horizon-days and Review-by 2026-09-01. Close 90 on the floor and 50 on Review-by:
    50 bps, not 10.
    DEC-SPLIT sold 10 at 100; a 2-for-1 split is dated after the 2026-07-11 horizon. Today's proceeds per
    share are 50. The close that day, already split-adjusted, is 40, so 20 * (50 - 40) / 100000 * 1e4 = 20 bps.
    Dividing that close by the split again would be 60."""
    both = {"id": "DEC-BOTH", "date": "2026-06-01", "tickers": "BOOK", "stance_raw": "SELL SSS and BUY TTT",
            "review_by": None, "outcome_raw": "open", "v2": {"horizon_days": 90}}
    floor = E("DEC-FLOOR", "2026-06-01", "UUU", "SELL at 100")
    floor["v2"] = {"horizon_days": 10}
    review = E("DEC-REVIEW", "2026-06-01", "VVV", "SELL at 100")
    review["review_by"] = "2026-09-01"
    split = E("DEC-SPLIT", "2026-06-01", "SPL", "SELL at 100")
    split["v2"] = {"horizon_days": 40}
    trades = pd.DataFrame([
        F(71, "TTT", "BUY", "2026-06-02", 10, 1000),
        F(72, "SSS", "SELL", "2026-06-05", 10, 1000),
        F(73, "UUU", "SELL", "2026-06-05", 10, 1000),
        F(74, "VVV", "SELL", "2026-06-05", 10, 1000),
        F(75, "SPL", "SELL", "2026-06-05", 10, 1000),
    ])
    nav = pd.DataFrame({"date": ["2026-06-01"], "nav_gbp": [100000.0]})
    pos = pd.DataFrame([{"date": "2026-09-15", "symbol": "TTT", "qty": 10.0, "value_gbp": 1100.0}])
    px = {"SSS": {"2026-07-05": 40.0, "2026-08-30": 80.0},
          "UUU": {"2026-06-11": 70.0, "2026-07-05": 40.0},
          "VVV": {"2026-07-05": 90.0, "2026-09-01": 50.0},
          "SPL": {"2026-07-11": 40.0}}

    def marks(yahoo, start, end):
        return _series(px.get(yahoo, {}))

    res = dl.build([both, floor, review, split], trades, nav, pos, asof="2026-09-15",
                   splits={"SPL": [("2026-08-01", 2.0)]}, marks_fn=marks)
    dec = {r["decision"]: r for r in res["decisions"]}
    check("followed sell: horizon mark is 20 bps, not the 30-day close", dec["DEC-BOTH"]["sell_avoided_bps"] == 20.0,
          str(dec.get("DEC-BOTH")))
    check("followed sell: the buy lot stays beside it, one row, total 30", dec["DEC-BOTH"]["unrealised_bps"] == 10.0
          and dec["DEC-BOTH"]["total_bps"] == 30.0 and res["summary"]["all"]["n"] == 4, str(res["summary"]["all"]))
    check("followed sell: a horizon inside 30 days uses the floor, 60 bps", dec["DEC-FLOOR"]["sell_avoided_bps"] == 60.0
          and dec["DEC-FLOOR"]["sell_open"] == 0, str(dec.get("DEC-FLOOR")))
    check("followed sell: Review-by is the horizon when Horizon-days is absent, 50 bps",
          dec["DEC-REVIEW"]["sell_avoided_bps"] == 50.0, str(dec.get("DEC-REVIEW")))
    check("followed sell: a split-adjusted close is not divided again, 20 bps",
          dec["DEC-SPLIT"]["sell_avoided_bps"] == 20.0, str(dec.get("DEC-SPLIT")))
    check("sterling LSE close is pence, so a sale mark uses pounds",
          float(dl.major_closes("BARC.L", quoted(pd.Series([1234.0]), "GBp")).iloc[0]) == 12.34)
    check("a USD London line is not divided by 100",
          float(dl.major_closes("IDTL.L", quoted(pd.Series([1234.0]), "USD")).iloc[0]) == 1234.0)
    check("nor is a London line Yahoo quotes in pounds",
          float(dl.major_closes("VGOV.L", quoted(pd.Series([15.785]), "GBP")).iloc[0]) == 15.785)

    opened = E("DEC-OPEN", "2026-06-01", "OOO", "SELL at 100")
    opened["v2"] = {"horizon_days": 90}
    open_trades = pd.DataFrame([F(76, "OOO", "SELL", "2026-06-05", 10, 1000)])
    open_res = dl.build([opened], open_trades, nav, pd.DataFrame(columns=["date", "symbol", "qty", "value_gbp"]),
                        asof="2026-06-20", splits={}, marks_fn=lambda y, s, e: _series({"2026-06-20": 90.0}))
    od = open_res["decisions"][0]
    # 10 * (100 - 90) / 100000 * 1e4 = 10; the horizon has not passed, so this is an open mark
    check("followed sell: before the horizon the latest close is an open mark, 10 bps",
          od["sell_avoided_bps"] == 10.0 and od["sell_open"] == 1 and open_res["summary"]["closed_only"]["n"] == 0,
          str(od))

    # EUR fill, won series. Sale-day rate is 0.0005 pounds per won, not the fill's 0.85 pounds per euro.
    # 1 * (680 - 1_000_000 * 0.0005) / 100000 * 1e4 = 18. Multiplying the won close by 0.85 is not 18.
    cross_e = E("DEC-XCCY", "2026-06-01", "ZZZ.KS", "SELL at 800")
    cross_e["v2"] = {"horizon_days": 40}
    cross_f = F(77, "ZZZ.KS", "SELL", "2026-06-05", 1, 680)
    cross_f["net_amount"] = 800
    cross_f["currency"] = "EUR"
    cross = dl.build([cross_e], pd.DataFrame([cross_f]), nav,
                     pd.DataFrame(columns=["date", "symbol", "qty", "value_gbp"]),
                     asof="2026-09-15", splits={},
                     marks_fn=lambda y, s, e: _series({"2026-07-11": 1_000_000.0}),
                     fx_fn=lambda ccy, day: 0.0005 if ccy == "KRW" and str(day)[:10] == "2026-06-05" else None)
    xd = {r["decision"]: r for r in cross["decisions"]}
    check("followed sell: a series in another currency uses the sale-day rate, 18 bps",
          xd.get("DEC-XCCY", {}).get("sell_avoided_bps") == 18.0, str(cross["decisions"]))

    # OUT is not in the map. The fill stores OUT.L, a sterling line, so the injected close is already in
    # pounds. 10 * (100 - 80) / 100000 * 1e4 = 20. Asking for OUT finds no close, so the sale stays unmarked.
    asked = []

    def listed_marks(yahoo, start, end):
        asked.append(yahoo)
        return quoted(_series({"2026-07-11": 80.0}), "GBP") if yahoo == "OUT.L" else _series({})

    listed_e = E("DEC-LIST", "2026-06-01", "OUT", "SELL at 100")
    listed_e["v2"] = {"horizon_days": 40}
    listed_f = F(78, "OUT", "SELL", "2026-06-05", 10, 1000)
    listed_f["yahoo"] = "OUT.L"
    listed_res = dl.build([listed_e], pd.DataFrame([listed_f]), nav,
                          pd.DataFrame(columns=["date", "symbol", "qty", "value_gbp"]),
                          asof="2026-09-15", splits={}, marks_fn=listed_marks)
    ld = {r["decision"]: r for r in listed_res["decisions"]}
    check("followed sell: a line outside the map is priced under the stored code, 20 bps",
          ld.get("DEC-LIST", {}).get("sell_avoided_bps") == 20.0 and asked == ["OUT.L"],
          str((asked, ld.get("DEC-LIST"))))
    return res


def override_table():
    """Orders against a call are keyed by decision and kept out of the hit rate. A buy keeps its lots. A sell
    is the followed-sell mark with the sign reversed. The call was right when the override lost (source: the
    ask to grade orders against a call in their own table).

    NAV 100000. DEC-AV avoided AAA: 10 bought at 100 and sold at 80, lot result -20 bps, so the call was right.
    DEC-UP avoided BBB: 10 bought at 100 and still held at 110, +10 bps, so the call was wrong.
    DEC-HO held CCC, Horizon-days 60 (2026-07-31, after the 30-day floor). 10 sold at 100; the close then is
    120. The followed-sell mark is -20 bps; reversed it is +20, and the call was right because the price rose."""
    av = E("DEC-AV", "2026-06-01", "AAA", "AVOID AAA")
    up = E("DEC-UP", "2026-06-01", "BBB", "AVOID BBB")
    ho = E("DEC-HO", "2026-06-01", "CCC", "HOLD CCC")
    ho["v2"] = {"horizon_days": 60}
    trades = pd.DataFrame([
        F(81, "AAA", "BUY", "2026-06-03", 10, 1000),
        F(82, "AAA", "SELL", "2026-06-20", 10, 800, pnl_gbp=-200),
        F(83, "BBB", "BUY", "2026-06-03", 10, 1000),
        F(84, "CCC", "SELL", "2026-06-04", 10, 1000),
    ])
    nav = pd.DataFrame({"date": ["2026-06-01"], "nav_gbp": [100000.0]})
    pos = pd.DataFrame([{"date": "2026-08-15", "symbol": "BBB", "qty": 10.0, "value_gbp": 1100.0}])

    def marks(yahoo, start, end):
        return _series({"2026-07-31": 120.0} if yahoo == "CCC" else {})

    res = dl.build([av, up, ho], trades, nav, pos, asof="2026-08-15", splits={}, marks_fn=marks)
    ov = {r["decision"]: r for r in res["overrides"]["decisions"]}
    check("override buy keeps its lot loss, -20 bps, and the call was right",
          ov["DEC-AV"]["buy_bps"] == -20.0 and ov["DEC-AV"]["call_right"] is True and ov["DEC-AV"]["side"] == "buy",
          str(ov.get("DEC-AV")))
    check("override buy that made money is a wrong call, +10 bps",
          ov["DEC-UP"]["buy_bps"] == 10.0 and ov["DEC-UP"]["call_right"] is False, str(ov.get("DEC-UP")))
    check("override sell is the followed-sell mark reversed, +20 bps, call right",
          ov["DEC-HO"]["sell_bps"] == 20.0 and ov["DEC-HO"]["buy_bps"] == 0.0 and ov["DEC-HO"]["call_right"] is True,
          str(ov.get("DEC-HO")))
    b, s = res["overrides"]["summary"]["buys"], res["overrides"]["summary"]["sells"]
    check("override table: 1 of 2 buy calls right, lots made -10 bps; the sell call right at +20",
          b == {"n": 2, "call_right": 1, "total_bps": -10.0} and s == {"n": 1, "call_right": 1, "total_bps": 20.0},
          str(res["overrides"]["summary"]))
    check("override payoff is on the call's credit, and none of it is in the decision hit rate",
          res["overrides"]["summary"]["all"]["n"] == 3 and res["overrides"]["summary"]["all"]["hit_rate"] == 0.667
          and res["overrides"]["summary"]["all"]["payoff_ratio"] == 2.0 and res["decisions"] == [],
          str(res["overrides"]["summary"]["all"]))
    return res


def wait_for_closes():
    """A buy after a fired WAIT-FOR trigger is tagged when closes are passed, and stays against when they are
    not, which the gaps say (source: the ask to check WAIT-FOR triggers with prices, and to skip that offline).

    DEC-W on 2026-06-01 waits for WWW at or below 90. The close is 100 on 2026-06-02 and 85 on 2026-06-10, so
    the trigger fires on 2026-06-10. A buy of 1 share on 2026-06-05 is before that. A buy of 4 on 2026-06-12
    is after it and inside 30 days. With closes, only the later buy is DEC-W's lot. Without closes, neither
    is, and the gaps name the skipped check."""
    e = E("DEC-W", "2026-06-01", "WWW", "WAIT-FOR a close at or below 90")
    e["v2"] = {"triggers": [{"kind": "price", "ticker": "WWW", "series": "close", "op": "<=", "level": 90.0,
                             "ccy": "USD", "raw": "WWW close <= 90 USD", "after": None, "requires": None,
                             "token": None}]}
    early, late = F(91, "WWW", "BUY", "2026-06-05", 1, 80), F(92, "WWW", "BUY", "2026-06-12", 4, 320)
    early["yahoo"] = late["yahoo"] = "WWW.L"
    trades = pd.DataFrame([early, late])
    nav = pd.DataFrame({"date": ["2026-06-01"], "nav_gbp": [100000.0]})
    pos = pd.DataFrame([{"date": "2026-06-20", "symbol": "WWW", "qty": 5.0, "value_gbp": 400.0}])
    closes = _series({"2026-06-02": 100.0, "2026-06-10": 85.0, "2026-06-12": 88.0})
    asked = []

    def closes_fn(yahoo, start):
        asked.append(yahoo)
        return closes

    on = dl.build([e], trades, nav, pos, asof="2026-06-20", splits={}, closes_fn=closes_fn)
    dec = {r["decision"]: r for r in on["decisions"]}
    w = dec.get("DEC-W") or {}
    check("WAIT-FOR: the buy after the trigger is tagged, the earlier buy is not",
          w.get("lots_open") == 1 and "WWW" in w.get("tickers", []), str(dec.get("DEC-W")))
    check("WAIT-FOR: a run that was given closes does not say the check was skipped",
          not any("WAIT-FOR triggers not checked" in g for g in on["gaps"]), str(on["gaps"]))
    off = dl.build([e], trades, nav, pos, asof="2026-06-20", splits={})
    check("WAIT-FOR: offline, the buy stays against and the gap says the check was skipped",
          "DEC-W" not in {r["decision"] for r in off["decisions"]}
          and any("WAIT-FOR triggers not checked" in g for g in off["gaps"]), str(off["gaps"]))
    check("WAIT-FOR: the close is read under the code stored on the fill",
          asked == ["WWW.L"], str(asked))
    return on


def main():
    res = dl.build(ENTRIES, TRADES, NAV, POS)
    dec = {r["decision"]: r for r in res["decisions"]}
    b = {r["bucket"]: r for r in res["buckets"]}
    # 80 / 100000 * 1e4 = 8 bps realised; 60 / 100000 * 1e4 = 6 bps unrealised
    check("DEC-A realised 8 bps", dec["DEC-A"]["realised_bps"] == 8.0, str(dec["DEC-A"]))
    check("DEC-A unrealised 6 bps", dec["DEC-A"]["unrealised_bps"] == 6.0)
    check("DEC-A has one open lot", dec["DEC-A"]["lots_open"] == 1)
    check("DEC-B realised -25 bps, closed", dec["DEC-B"]["total_bps"] == -25.0 and dec["DEC-B"]["lots_open"] == 0)
    check("untagged buy goes to off_committee, not a decision", b["off_committee"]["lots_open"] == 0
          and "CCC" in b["off_committee"]["tickers"] and "DEC-C" not in dec)
    # 30 / 100000 * 1e4 = 3 bps from the sell with no buy
    check("sell with no buy uses broker P&L in pre_history", b["pre_history"]["realised_bps"] == 3.0)
    s = res["summary"]["all"]
    # wins [14], losses [-25]: hit 1/2; payoff 14 / 25 = 0.56
    check("hit rate 0.5 over two decisions", s["n"] == 2 and s["hit_rate"] == 0.5)
    check("payoff ratio 0.56", s["payoff_ratio"] == 0.56, str(s))
    check("closed-only covers DEC-B alone", res["summary"]["closed_only"]["n"] == 1
          and res["summary"]["closed_only"]["total_bps"] == -25.0)

    # a larger NAV shrinks the same pound result: size weighting, not a count of wins
    big = dl.build(ENTRIES, TRADES, NAV.assign(nav_gbp=200000.0), POS)
    check("doubling NAV halves bps", {r["decision"]: r["total_bps"] for r in big["decisions"]}
          == {"DEC-A": 7.0, "DEC-B": -12.5})

    # no quantities, prices or GBP amounts in what is written
    banned = {"size", "price", "qty", "net_gbp", "net_amount", "value_gbp", "realized_pnl_gbp", "amount"}
    keys = set()

    def walk(x):
        if isinstance(x, dict):
            keys.update(x)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    # TRADES has no transfer_tax column, as a trades.csv written before it: its 6 stock fills are named
    check("fills with no transfer tax recorded are a gap",
          any(g.startswith("6 stock fill(s) have no transfer tax recorded") for g in res["gaps"]), str(res["gaps"]))

    for out in (res, opening_lots(), split_carried(), transfer_taxed(), average_cost_fill(), taxed_apart(),
                followed_sells(), override_table(), wait_for_closes()):
        walk(json.loads(json.dumps(out)))
    check("output holds no amount fields", not (keys & banned), str(keys & banned))

    # this book's history starts 2026-01-06, a day after DEC-A: DDD's opening lot may have been bought under it
    check("history starting after the first decision is flagged", res["pre_history"]["predates_first_decision"] is False
          and any("after the first decision" in g for g in res["gaps"]), str(res["gaps"]))

    split_lookup()
    stale_codes()

    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
        sys.exit(1)
    print("\nall ok")


if __name__ == "__main__":
    main()
