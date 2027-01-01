"""Offline tests for the coffee wiring and the roll-yield same-contract guard in commodity_carry."""
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

import commodity_carry as cc  # noqa: E402
import common  # noqa: E402
import decision_scoring  # noqa: E402
import positioning  # noqa: E402
from served_prices import quoted  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"{'ok' if cond else 'FAIL':4s}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def test_wiring():
    check("coffee symbol", cc.COMMODITIES.get("coffee") == "KC=F")
    check("coffee COT market", positioning.COT_MARKETS.get("coffee") == "COFFEE C")
    check("coffee ETC map", cc._ETC_MAP.get("coffee") == "COFF.L")
    sym, months = cc._next_deferred("coffee", asof=pd.Timestamp("2026-11-19"))
    check("coffee deferred is a KC NYB contract", sym is not None and sym.startswith("KC") and sym.endswith(".NYB"), str(sym))


def test_same_contract_guard():
    # front already equals the first deferred pick -> next listed contract, spacing-annualised
    prices = {"KCH27.NYB": 276.35, "KCZ27.NYB": 254.45}
    orig_hist, orig_next = cc.yf_history, cc._next_deferred
    calls = {"n": 0}

    def fake_next(key, asof=None, min_months=3):
        calls["n"] += 1
        return ("KCH27.NYB", 4) if min_months <= 4 else ("KCZ27.NYB", 13)

    cc._DEFERRED["coffee"] = "KCH27.NYB"
    cc.yf_history = lambda sym, period="1mo": pd.DataFrame({"Close": [prices[sym]]})
    cc._next_deferred = fake_next
    try:
        roll, state, meta = cc._roll_yield("coffee", pd.Series([276.35]))
    finally:
        cc.yf_history, cc._next_deferred = orig_hist, orig_next
    check("guard: backwardation detected", state == "backwardation", f"{roll} {state}")
    check("guard: annualised over 9m spacing", roll is not None and abs(roll - 11.5) < 0.1, str(roll))


def test_usd_quoted_lse_lines():
    usd = quoted(pd.Series(dtype=float), "USD")
    pence = quoted(pd.Series(dtype=float), "GBp")
    check("COFF.L quotes in USD", common.quote_currency("COFF.L", usd) == "USD")
    check("WEAT.L quotes in USD", common.quote_currency("WEAT.L", usd) == "USD")
    check("sterling quotes convert to GBP exposure", common.quote_currency("SGLN.L", pence) == "GBP"
          and common.quote_currency("RR.L", pence) == "GBP")
    check("USD figure matches COFF.L", decision_scoring.ccy_matches("USD", "COFF.L", usd))
    check("GBp figure rejected for COFF.L", not decision_scoring.ccy_matches("GBp", "COFF.L", usd))
    check("GBp still required for SGLN.L", decision_scoring.ccy_matches("GBp", "SGLN.L", pence)
          and not decision_scoring.ccy_matches("USD", "SGLN.L", pence))


if __name__ == "__main__":
    test_usd_quoted_lse_lines()
    test_wiring()
    test_same_contract_guard()
    sys.exit(1 if FAILURES else 0)
