"""A directly held bond (broker asset_class BOND) is rates duration: in the book snapshot, the limits
gate and the performance store. All figures and instruments here are made up. Offline.

Run: python tests/test_bond_classification.py   (exit 0 = all pass; one line per test)
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import limits_gate as lg  # noqa: E402
import perf_store as ps  # noqa: E402
import portfolio_context as pc  # noqa: E402

BOND = "XXGOV 1.5 Jan15'31 IBCID000000001"      # in no cluster and on no list
NAV = 100000.0


def position(desc, value, broker_class):
    return {"contract_description": desc, "currency": "GBP", "position": 10, "market_price": value / 10,
            "market_value": value, "average_price": value / 10, "unrealized_pnl": 0.0, "asset_class": broker_class}


def raw_pull():
    held = [position(BOND + " @TESTBOND", 6000.0, "BOND"), position("IGLT @LSEETF", 4000.0, "STK"),
            position("ZZZZ", 500.0, "STK")]
    return {"as_of": "2026-03-04", "summary": {"currency": "GBP", "net_liquidation": NAV, "total_cash_value": 89500.0,
                                               "gross_position_value": 10500.0, "leverage": 0, "initial_margin": 0},
            "balances": [{"currency": "BASE", "exchange_rate": 1.0, "net_liquidation_value": NAV}],
            "positions": held,
            "performance_twr": {"cps": {}, "nav_now": NAV, "nav_peak_ytd": NAV, "nav_peak_ytd_date": "20260304"}}


def test_snapshot_counts_a_held_bond_as_rates_duration():
    ctx = pc.build(raw_pull())
    row = next(r for r in ctx["rows"] if r["ticker"] == BOND)
    assert (row["cluster"], row["asset_class"], row["broker_asset_class"]) == ("rates_duration", "rates", "BOND"), row
    sleeve = ctx["clusters"]["rates_duration"]
    assert sorted(sleeve["names"]) == sorted([BOND, "IGLT"]) and abs(sleeve["weight"] - 0.10) < 1e-9, sleeve
    # a share the taxonomy does not know is still a classification question
    assert ctx["classification"]["unclassified"] == ["ZZZZ"], ctx["classification"]


def test_taxonomy_entry_wins_over_the_bond_default():
    real = pc.CLUSTER
    try:
        pc.CLUSTER = {**real, BOND: "credit"}
        assert pc.cluster_of(BOND, "BOND") == "credit"
    finally:
        pc.CLUSTER = real
    assert pc.cluster_of(BOND, "BOND") == "rates_duration" and pc.cluster_of(BOND, "STK") == "unclassified"
    assert pc.cluster_of(BOND) == "unclassified"


def test_limits_gate_does_not_flag_a_held_bond():
    for snapshot in (raw_pull(), pc.build(raw_pull())):       # raw pull and committed portfolio_context.json
        got = lg.evaluate(lg.holdings_from_snapshot(snapshot))["classification"]
        assert got["unclassified"] == ["ZZZZ"] and BOND not in got["whitelisted"], got
    # without the broker's tag the name alone says nothing: flagged, not silently placed
    bare = {"nav": NAV, "cash": 94000.0, "rows": [{"ticker": BOND, "gbp": 6000.0}]}
    assert lg.evaluate(lg.holdings_from_snapshot(bare))["classification"]["unclassified"] == [BOND]


def test_positions_store_row():
    rows = ps.position_rows(pc.build(raw_pull()), "2026-03-04T18:00:00Z")
    row = rows[rows["symbol"] == BOND].iloc[0]
    assert (row["theme"], row["asset_class"]) == ("rates_duration", "rates"), row.to_dict()


def test_trade_theme():
    def fill(tid, symbol, sec_type):
        return {"trade_id": tid, "trade_time": "2026-03-02T10:00:00Z", "symbol": symbol, "sec_type": sec_type,
                "side": "BUY", "size": 1000, "price": 90.0, "net_amount": 900.0, "currency": "GBP"}
    fills = [fill("1", "XXGOV", "BOND"), fill("2", "ZZZZ", "STK"), fill("3", "GBP.USD", "CASH")]
    df, added = ps.merge_trades(ps.empty("trades"), fills, "2026-03-04T18:00:00Z", themes={})
    assert added == 3 and dict(zip(df["symbol"], df["theme"])) == {
        "XXGOV": "rates_duration", "ZZZZ": "unclassified", "GBP.USD": "fx"}, df[["symbol", "theme"]]
    assert ps.theme_of("XXGOV", "BOND", {"XXGOV": "credit"}) == "credit"
    # a row stored before this rule is relabelled on the next sync
    df.loc[df["symbol"] == "XXGOV", "theme"] = "unclassified"
    again, _ = ps.merge_trades(df, [], "2026-03-05T18:00:00Z", themes={})
    assert again.loc[again["symbol"] == "XXGOV", "theme"].iloc[0] == "rates_duration"


if __name__ == "__main__":
    failures = []
    for name, fn in sorted((k, v) for k, v in globals().items() if k.startswith("test_")):
        try:
            fn()
            print(f"ok    {name}")
        except AssertionError as e:
            print(f"FAIL  {name}  {str(e)[:300]}")
            failures.append(name)
    print(f"\n{len(failures)} failure(s)")
    sys.exit(1 if failures else 0)
