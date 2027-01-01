"""Offline regressions for the ticker list in thesis post summaries."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from common import IBKR_YAHOO
from thesis_summary import summarize


class ThesisSummaryTests(unittest.TestCase):
    def test_prose_ticker_lines(self):
        """Regression for the thesis post summary's handling of legacy ticker prose."""
        cases = (
            ("basket capped in log order", "DEC-901",
             "ZQAB (NYSE, USD) — basket includes QV2H.SG, VQCM, NXQO, PZVX",
             ["ZQAB", "QV2H.SG", "VQCM", "NXQO"]),
            ("ADR and peers excluded", "DEC-902",
             "9968.T (ADR ZKQPY / ZKQPF); peers VQCM NXQO PZVX 9937.T",
             ["9968.T"]),
            ("alias collapsed and metadata excluded", "DEC-903",
             "ZQFX / ZQFX.L; reference pair EUR/CHF; ISIN XS1234567896",
             ["ZQFX.L"]),
        )
        with tempfile.TemporaryDirectory() as tmp, patch.dict(IBKR_YAHOO, {"ZQFX": "ZQFX.L"}):
            log = Path(tmp) / "DECISION_LOG.md"
            for case, dec_id, line, expected in cases:
                with self.subTest(case=case):
                    log.write_text(f"### {dec_id} — 2025-02-06 — Ticker regression\n- Ticker(s): {line}\n",
                                   encoding="utf-8")
                    summary = summarize(dec_id=dec_id, log_path=log)
                    self.assertEqual(summary["tickers"], expected)


if __name__ == "__main__":
    unittest.main()
