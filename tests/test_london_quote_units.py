"""London market data must supply the currency for price levels and GBP returns."""
import datetime as dt
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import common  # noqa: E402
import decision_review as review  # noqa: E402
import decision_scoring as scoring  # noqa: E402
import scorecard  # noqa: E402
from served_prices import served_by_yahoo  # noqa: E402

# Yahoo v8 chart metadata and closes for the final two London sessions of 2026. FX closes below
# are on the sessions they closed, before Yahoo's one-row date shift in the served fixture.
DATES = pd.to_datetime(["2026-12-30", "2026-12-31"])


def closes(values, units=None):
    series = pd.Series(values, index=DATES)
    if units is not None:
        series.attrs["quote_units"] = units
    return series


class LondonQuoteUnitsTest(unittest.TestCase):
    def test_yahoo_chart_pence_units_travel_with_traded_closes(self):
        path = Path(__file__).parent / "fixtures" / "yahoo_chart" / "VOD.L_2024-06_1d.json"
        with patch.object(common, "_yf_leg", return_value=None), patch.dict(os.environ, {"IC_CACHE_TTL": "0"}),                 patch.object(common.urllib.request, "urlopen", return_value=io.BytesIO(path.read_bytes())):
            prices = common.traded_history("VOD.L", "1mo")["Close"]
        self.assertEqual(prices.attrs.get("quote_units"), "GBp")
        self.assertEqual(prices.loc["2024-06-03"], 76.5)

    def test_stops_use_the_units_of_the_served_closes(self):
        for ticker, units, values, level, op in (
            ("TURU.L", "USD", [51.705, 52.51], 52.0, ">"),
            ("WDEF.L", "EUR", [35.055, 35.01], 35.03, "<"),
            ("AGBP.L", "GBP", [4.56525, 4.557], 4.56, "<"),
        ):
            with self.subTest(ticker=ticker):
                series = closes(values, units)
                line = scoring.parse_machine_v2([f"- Kill: {ticker} close {op} {level} {units}"])["kills"][0]
                result = review.eval_price_line(line, series, dt.date(2026, 12, 30), dt.date(2026, 12, 31))
                self.assertEqual((result["fired"], result["first_date"], result["gap"]), (True, "2026-12-31", None))

    def test_scorecard_includes_usd_and_eur_fx_for_london_prices(self):
        # common moves Yahoo's FX close labels back a weekday to the session that traded.
        fx_dates = pd.to_datetime(["2026-12-30", "2026-12-31", "2027-01-01"])
        served = {
            "TURU.L": closes([51.705, 52.51], "USD"),
            "WDEF.L": closes([35.055, 35.01], "EUR"),
            "USDGBP=X": pd.Series([0.7854, 0.78735, 0.78946], index=fx_dates),
            "EURGBP=X": pd.Series([0.8347, 0.83435, 0.83152], index=fx_dates),
        }
        with served_by_yahoo(served):
            errors = []
            prices = scorecard.make_prices(dt.date(2026, 12, 30), errors)
            for ticker, expected in (("TURU.L", 52.51 * 0.78946 / (51.705 * 0.78735) - 1),
                                     ("WDEF.L", 35.01 * 0.83152 / (35.055 * 0.83435) - 1)):
                with self.subTest(ticker=ticker):
                    self.assertAlmostEqual(prices(ticker)["gbp"].pct_change().iloc[-1], expected)
            self.assertEqual(errors, [])

    def test_unknown_london_units_are_not_assumed_to_be_pence(self):
        series = closes([126.50, 126.40])
        line = scoring.parse_machine_v2(["- Kill: VOD.L close < 126.45 GBp"])["kills"][0]
        result = review.eval_price_line(line, series, dt.date(2026, 12, 30), dt.date(2026, 12, 31))
        self.assertIsNone(result["fired"])
        self.assertIn("quote currency missing", result["gap"])


if __name__ == "__main__":
    unittest.main()
