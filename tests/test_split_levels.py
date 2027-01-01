"""Price levels written before a stock split are compared with split-adjusted closes.

Intent: a level, band, scenario target or fair-value band typed on the entry date records the share
basis of that day, while Yahoo restates earlier closes for a later split. Each level must be put on
the closes' share basis before it is tested, in the scorecard, review sweep, digest, adherence and
fill tags. The fixture is an invented Tokyo-listed line with an invented 5-for-1 split and invented
prices; the scorecard's Ref-price keeps its entry-close fallback for a quote typed before a split
(covered in tests/test_ref_price_returns.py).
"""
import datetime
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import adherence as ad  # noqa: E402
import decision_review as dr  # noqa: E402
import fill_tags as ft  # noqa: E402
import scorecard as sc  # noqa: E402
from served_prices import served_by_yahoo  # noqa: E402

SPLT = pd.DataFrame(
    {"Close": [12000.0, 11400.0, 11600.0, 10300.0, 9500.0, 9600.0, 8400.0, 8300.0],
     "Stock Splits": [0.0, 0.0, 5.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
    index=pd.to_datetime(["2026-07-15", "2026-08-19", "2026-08-20", "2026-09-10", "2026-09-11",
                          "2026-09-14", "2026-10-02", "2026-11-30"]),
)
STANCE = ("WAIT-FOR / PASS at ¥71,300. Conditional accumulate first tranche ¥44,000–50,000; "
          "deep-value add ¥26,000–33,000")


def entry_text(dec_id="DEC-20260715-090000", ticker="SPLT.T", date="2026-07-15", stance=STANCE,
               ref="¥71,300", review="2026-10-15", extra=()):
    return "\n".join([f"### {dec_id} — {date} — {ticker} (thesis)", f"- Ticker(s): {ticker}",
                      f"- Ref-price: {ref}", f"- Stance: {stance}", f"- Review-by: {review}", *extra,
                      "- Decision:", "  - x", "- Rationale:", "  - x", "- Context: x", "- Agents/Tools: x",
                      "- Kill / invalidation: none written", "- Outcome: open", ""])


def parsed(**kw):
    return dr._parse_lines(entry_text(**kw).splitlines())[0]


def with_trades(ticker_frame, func):
    with served_by_yahoo({tk: frame for tk, frame in ticker_frame.items()}), \
            patch.object(sc, "to_base_prices", lambda s, *a, **k: s):
        return func()


def test_on_closes_basis_scales_the_typed_price_once():
    s = SPLT["Close"].copy()
    s.attrs["stock_splits"] = pd.Series([5.0], index=pd.to_datetime(["2026-08-20"]))
    ln = {"kind": "price", "ticker": "SPLT.T", "series": "close", "op": "<=", "level": 50000.0,
          "ccy": "JPY", "raw": "SPLT.T close <= 50000 JPY"}
    adj = dr.on_closes_basis(ln, s, datetime.date(2026, 7, 15))
    assert adj["level"] == 10000.0 and adj["raw"] == "SPLT.T close <= 10000 JPY"
    assert adj["written_level"] == 50000.0 and ln["level"] == 50000.0
    assert dr.on_closes_basis(adj, s, datetime.date(2026, 7, 15)) == adj
    macro = {"kind": "price", "ticker": "FRED:DGS10", "label": "US 10y", "unit": "%", "series": "close",
             "op": ">=", "level": 5.0}
    assert dr.on_closes_basis(macro, s, datetime.date(2026, 7, 15)) is macro


def test_sweep_reads_pre_split_stance_band_on_the_closes_basis():
    def run():
        e = parsed()
        return dr.evaluate_entry(e, "2026-10-05", text=entry_text())
    row = with_trades({"SPLT.T": SPLT}, run)
    levels = row["levels"]
    assert [x["line"] for x in levels] == ["SPLT.T close <= 10000 JPY", "SPLT.T close <= 6600 JPY"], levels
    assert levels[0]["fired"] is True and levels[0]["first_date"] == "2026-09-11", levels[0]
    assert levels[1]["fired"] is False, levels[1]


def test_sweep_machine_trigger_before_split_fires_on_the_adjusted_level():
    extra = ("- Trigger: SPLT.T close <= 50000 JPY -> BUY",)
    def run():
        e = parsed(extra=extra)
        return dr.evaluate_entry(e, "2026-10-05", text=entry_text(extra=extra))
    row = with_trades({"SPLT.T": SPLT}, run)
    trig = row["triggers"]
    assert len(trig) == 1 and trig[0]["line"] == "SPLT.T close <= 10000 JPY", trig
    assert trig[0]["fired"] is True and trig[0]["first_date"] == "2026-09-11", trig[0]


def test_digest_lists_the_pre_split_band_on_the_adjusted_level():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        os.makedirs(ddir)
        with open(os.path.join(ddir, "DEC-20260715-090000.md"), "w", encoding="utf-8") as fh:
            fh.write(entry_text())
        d = with_trades({"SPLT.T": SPLT}, lambda: dr.digest(ddir, "2026-09-25"))
        hits = [(r["line"], r["first_date"]) for r in d["fired_prose"]]
        assert hits == [("SPLT.T close <= 10000 JPY", "2026-09-11")], hits
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_adherence_starts_the_wait_window_at_the_adjusted_hit():
    e = parsed()
    fills = [("2026-07-15", "BUY", "VWRP.L", "VWRP.L"), ("2026-09-14", "BUY", "SPLT.T", "SPLT.T")]
    res = with_trades({"SPLT.T": SPLT},
                      lambda: ad.build([e], fills, closes_fn=dr._fetch_closes))
    rows = [r for c in res["entries"].values() for r in c if r["ticker"] == "SPLT.T"]
    assert len(rows) == 1 and rows[0]["class"] == "followed" and rows[0]["days_to_first_fill"] == 3, rows


def test_fill_tags_tag_a_buy_after_the_adjusted_hit():
    e = parsed()
    trades = [{"trade_id": "t1", "order_id": "o1", "symbol": "SPLT.T", "sec_type": "STK", "side": "BUY",
               "trade_time": "2026-09-14T09:00:00Z"}]
    res = with_trades({"SPLT.T": SPLT}, lambda: ft.build([e], trades, closes_fn=dr._fetch_closes))
    rows = [(r["ticker"], r["date"], r["class"], r.get("trigger_fired")) for r in res["orders"]]
    assert rows == [("SPLT.T", "2026-09-14", "tagged", True)], (rows, res["gaps"])


def test_scorecard_wait_levels_use_the_closes_basis():
    def run():
        e = parsed()
        prices = sc.make_prices(datetime.date(2026, 7, 15), [])
        return sc.score_one(e, "2026-12-31", prices)
    row = with_trades({"SPLT.T": SPLT}, run)
    wf = row["wait_for"]
    assert wf["levels"] == ["SPLT.T close <= 10000 JPY", "SPLT.T close <= 6600 JPY"], wf
    assert wf["filled"] is True and wf["first_fill"] == "2026-09-11", wf
    want = ((8400.0 / 9500.0 - 1.0) - (8400.0 / 12000.0 - 1.0)) * 100.0
    assert abs(wf["waiting_gain_pct"] - round(want, 2)) <= 0.011, (wf["waiting_gain_pct"], want)


def test_scorecard_fair_value_band_before_split_uses_the_closes_basis():
    extra = ("- Horizon-days: 90", "- Fair-value: 30000 / 60000 / 90000 JPY")
    def run():
        e = parsed(extra=extra)
        prices = sc.make_prices(datetime.date(2026, 7, 15), [])
        return sc.score_one(e, "2026-12-31", prices)
    row = with_trades({"SPLT.T": SPLT}, run)
    assert row["fair_value"]["inside_band"] is True, row["fair_value"]


if __name__ == "__main__":
    for fn in (test_on_closes_basis_scales_the_typed_price_once,
               test_sweep_reads_pre_split_stance_band_on_the_closes_basis,
               test_sweep_machine_trigger_before_split_fires_on_the_adjusted_level,
               test_digest_lists_the_pre_split_band_on_the_adjusted_level,
               test_adherence_starts_the_wait_window_at_the_adjusted_hit,
               test_fill_tags_tag_a_buy_after_the_adjusted_hit,
               test_scorecard_wait_levels_use_the_closes_basis,
               test_scorecard_fair_value_band_before_split_uses_the_closes_basis):
        fn()
        print("ok  " + fn.__name__)
    print("all split level tests passed")
