"""Regression for a pre-split Ref-price scored against Yahoo's adjusted closes."""
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import common  # noqa: E402
import decision_scoring as ds  # noqa: E402
from served_prices import served_by_yahoo  # noqa: E402


class ScoringSplitTests(unittest.TestCase):
    def score_tokyo_electron(self, asof, ref_price_raw="¥59,660"):
        # A hypothetical call at the 13 August opening price; the closes and split are Yahoo market data.
        entry = {"id": "DEC-001", "date": "2026-08-13", "tickers": "8035.T", "ref_price_raw": ref_price_raw,
                 "stance_raw": "WATCH"}
        tokyo_electron = pd.DataFrame(
            {"Close": [11806.357421875, 11505.0, 8136.0], "Stock Splits": [0.0, 5.0, 0.0]},
            index=pd.to_datetime(["2026-08-13", "2026-09-29", "2026-12-30"]),
        )
        spy = pd.DataFrame({"Close": [773.4315, 729.61]},
                           index=pd.to_datetime(["2026-08-13", "2026-12-30"]))
        prices = {"8035.T": tokyo_electron, "SPY": spy}
        errors = []
        with served_by_yahoo(prices):
            ds.score_entry(entry, errors, asof)
        self.assertFalse(errors)
        return entry

    def test_uses_split_adjusted_reference_for_return_and_drift(self):
        result = self.score_tokyo_electron("2026-12-30")
        self.assertEqual(result["pct_move_since_ref"], -31.81)  # 8136 / (59660 / 5) - 1
        self.assertEqual(result["excess_move_pct"], -26.15)  # subtract SPY's move from 773.4315 to 729.61
        self.assertNotIn("ref_price_flag", result)
        self.assertEqual(result["ref_price"], 59660)
        self.assertEqual(result["split_adjusted_ref_price"], 11932)
        self.assertEqual(result["call"], "informational")

    def test_uses_price_basis_even_when_score_date_precedes_split(self):
        result = self.score_tokyo_electron("2026-08-13")
        self.assertEqual(result["pct_move_since_ref"], -1.05)  # 11806.357421875 / 11932 - 1

    def test_unexplained_drift_still_flags_the_logged_price(self):
        # The 7 August close is stale for this call even after adjusting for the split.
        result = self.score_tokyo_electron("2026-12-30", "¥54,500")
        self.assertNotIn("split_adjusted_ref_price", result)
        self.assertIn("+361.6%", result["ref_price_flag"])

    def test_chart_price_fallback_keeps_split_events(self):
        # Yahoo's NVDA chart, trimmed to the last pre-split and first post-split sessions.
        market = {
            "meta": {"exchangeTimezoneName": "America/New_York"},
            "timestamp": [1717767000, 1718026200],
            "indicators": {
                "quote": [{"open": [119.7699966430664, 120.37000274658203],
                           "high": [121.69200134277344, 123.0999984741211],
                           "low": [118.02200317382812, 117.01000213623047],
                           "close": [120.88800048828125, 121.79000091552734],
                           "volume": [412386000, 313434100]}],
                "adjclose": [{"adjclose": [120.35192108154297, 121.24993133544922]}],
            },
            "events": {"splits": {"1718026200": {"date": 1718026200, "numerator": 10.0, "denominator": 1.0}}},
        }
        payload = json.dumps({"chart": {"result": [market]}}).encode("utf-8")
        with (patch.dict("os.environ", {"IC_CACHE_TTL": "0"}),
              patch.object(common, "_yf_leg", side_effect=ConnectionResetError),
              patch.object(common.urllib.request, "urlopen", return_value=io.BytesIO(payload))):
            hist = common.yf_history("NVDA", "1mo")
        self.assertEqual(hist.attrs["price_source"], "yahoo_chart")
        self.assertEqual(hist.loc[pd.Timestamp("2024-06-10"), "Stock Splits"], 10.0)


if __name__ == "__main__":
    unittest.main()
