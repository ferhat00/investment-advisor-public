"""INV-68 and INV-76: adherence, fill tags and the scorecard use the sweep's Stance levels for waiting decisions.

Replay the digest fixture's invented entries and historical market closes against hypothetical buy dates.
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import adherence as ad  # noqa: E402
import fill_tags as ft  # noqa: E402
import scorecard as sc  # noqa: E402
from common import yahoo_symbol  # noqa: E402
from decision_scoring import _parse_price_line  # noqa: E402
from test_digest_levels import ENTRIES, closes_fn  # noqa: E402
from test_ticker_readers import ASML_CLOSES  # noqa: E402


def entry(symbol, stance=None):
    dec, tickers, logged_stance, _ = next(e for e in ENTRIES if e[1].split(",")[0] == symbol)
    d = dec[4:12]
    return {"id": dec, "tickers": tickers, "date": f"{d[:4]}-{d[4:6]}-{d[6:]}",
            "stance_raw": stance or logged_stance}


def classify(entry, *buys, prices=closes_fn):
    fills = sorted([(day, "BUY", yahoo_symbol(ticker), ticker) for ticker, day in buys]
                   + [(entry["date"], "BUY", "VWRP.L", "VWRP.L")])
    adherence = ad.build([entry], fills, closes_fn=prices)
    return {row["ticker"]: (row["class"], row["days_to_first_fill"])
            for rows in adherence["entries"].values() for row in rows}


def tags(entry, *buys, prices=closes_fn):
    trades = [{"trade_id": i, "order_id": i, "symbol": symbol, "sec_type": "STK", "side": "BUY",
               "trade_time": f"{day}T09:{i:02}:00Z"} for i, (symbol, day) in enumerate(buys)]
    result = ft.build([entry], trades, closes_fn=prices)
    assert not any("trigger prices unavailable" in g for g in result["gaps"]), result["gaps"]
    return {(r["ticker"], r["date"]): (r["class"], r.get("trigger_fired", False)) for r in result["orders"]}


def waited(entry, prices=closes_fn):
    """The scorecard's WAIT-FOR comparison: (levels read, first fill)."""
    def series(ticker):
        if ticker not in (entry["tickers"], "ASML", "ASML.AS"):
            return None   # no benchmark closes: the comparison does not need them
        s = prices(ticker, pd.Timestamp("2026-01-01"))
        return {"local": s, "gbp": s, "traded": lambda: s}

    wait = sc.score_one(entry, "2026-12-31", series)["wait_for"]
    return wait["levels"], wait["first_fill"]


def test_dated_gate():
    mmm = entry("MMM")
    before, gate = ("MMM", "2026-11-20"), ("MMM", "2026-12-21")
    assert classify(mmm, before, gate) == {"MMM": ("contradicted", 1)}
    assert tags(mmm, before, gate) == {before: ("against", False), gate: ("off_committee", False)}
    # MMM closed at 178.47 on the entry date, but not at or below 181 from the 21 Dec gate on.
    assert waited(mmm) == (["MMM close <= 181 USD | after: 2026-12-21"], None)


def test_range_on_gate_date():
    # CAG closed at 14.55 on the gate date. The 11 Dec buy came 29 days later, outside the entry window.
    cag = entry("CAG", "WAIT-FOR price 14-14.7 after 2026-11-12")
    edge, late = ("CAG", "2026-11-12"), ("CAG", "2026-12-11")
    assert classify(cag, late) == {"CAG": ("followed", 29)}
    assert tags(cag, edge, late) == dict.fromkeys((edge, late), ("tagged", True))
    assert waited(cag) == (["CAG close <= 14.7 USD | after: 2026-11-12"], "2026-11-12")


def test_upside_range():
    hsy = entry("HSY", "WAIT-FOR reclaim 177.5-185")
    # The entry close was 174.05, and the first close in the upside range was 182.57 on 25 Nov.
    early, hit = ("HSY", "2026-11-20"), ("HSY", "2026-11-25")
    assert classify(hsy, early, hit) == {"HSY": ("followed", 0)}
    assert tags(hsy, early, hit) == {early: ("against", False), hit: ("tagged", True)}
    assert waited(hsy) == (["HSY close >= 177.5 USD"], "2026-11-25")


def test_multi_ticker_attribution():
    multi = entry("BAS.DE")
    # Use the broker's bare BAS code. BAS.DE closed at 51.19; KO never closed at or below 90 before the order.
    multi["tickers"] += ",KO"
    multi["stance_raw"] += "; KO <=$90"
    bas, ko, vw = ((t, "2026-11-18") for t in ("BAS", "KO", "VOW3.DE"))
    assert classify(multi, bas, ko, vw) == {"BAS.DE": ("followed", 0), "KO": ("contradicted", 13)}
    assert tags(multi, bas, ko, vw) == {bas: ("tagged", True), ko: ("against", False), vw: ("against", False)}


def test_withdrawn_level():
    clx = entry("CLX", "WAIT-FOR below 95 USD; the 2 Nov WAIT-FOR <=$104.50 is not carried forward")
    buy = ("CLX", "2026-12-31")
    assert classify(clx, buy) == {"CLX": ("contradicted", 12)}
    assert tags(clx, buy) == {buy: ("against", False)}
    assert waited(clx) == (["CLX close < 95 USD"], None)


def test_explicit_price_trigger_takes_precedence():
    cag = entry("CAG")
    line, _ = _parse_price_line("CAG close <= 13.50 USD -> BUY", allow_token=True)
    cag["v2"] = {"triggers": [line]}
    early, hit = ("CAG", "2026-11-13"), ("CAG", "2026-12-14")
    assert classify(cag, early, hit) == {"CAG": ("followed", 0)}
    assert tags(cag, early, hit) == {early: ("against", False), hit: ("tagged", True)}
    assert waited(cag) == (["CAG close <= 13.50 USD -> BUY"], "2026-12-14")


def test_uses_listing_named_by_stance():
    # The USD level misses NASDAQ's 1367.67 close, but would wrongly hit Amsterdam's 1294.60 close.
    asml = {"id": "DEC-999", "tickers": "ASML", "date": "2026-12-01", "ref_price_raw": "1700 USD",
            "stance_raw": "WAIT-FOR <=$1,300"}
    buy = ("ASML", "2026-12-30")

    def prices(ticker, _):
        return ASML_CLOSES[ticker]

    assert classify(asml, buy, prices=prices) == {"ASML.AS": ("contradicted", 29)}
    assert tags(asml, buy, prices=prices) == {buy: ("against", False)}
    assert waited(asml, prices) == (["ASML close <= 1300 USD"], None)
    asml["stance_raw"] = "WAIT-FOR <=$1,400"
    assert classify(asml, buy, prices=prices) == {"ASML.AS": ("followed", 0)}
    assert tags(asml, buy, prices=prices) == {buy: ("tagged", True)}
    assert waited(asml, prices) == (["ASML close <= 1400 USD"], "2026-12-30")


if __name__ == "__main__":
    for test in (test_dated_gate, test_range_on_gate_date, test_upside_range, test_multi_ticker_attribution,
                 test_withdrawn_level, test_explicit_price_trigger_takes_precedence, test_uses_listing_named_by_stance):
        test()
        print(f"ok  {test.__name__}")
