"""Regression coverage for the reported loss of decisions under repeated legacy ids.

The public test suite uses disposable decision logs and order scenarios, not the private archive.
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import adherence  # noqa: E402
import decision_ledger  # noqa: E402
import decision_scoring  # noqa: E402
import fill_tags  # noqa: E402
import seat_value  # noqa: E402


def entry(dec_id, date, ticker, stance, extra=""):
    return (f"### {dec_id} — {date} — Decision on {ticker} (thesis)\n"
            f"- Ticker(s): {ticker}\n- Stance: {stance}\n{extra}\n")


def order(date, ticker, side):
    return {"symbol": ticker, "side": side, "sec_type": "STK", "trade_time": f"{date}T15:00:00Z"}


class RepeatedLegacyIds(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "DECISION_LOG.md"
        self.decisions = Path(tmp.name) / "decisions"
        self.decisions.mkdir()

    def test_adherence_classifies_both_same_day_calls_and_reads_current_files_once(self):
        day = "2026-03-12"
        self.log.write_text(entry("DEC-009", day, "MCD", "BUY") + entry("DEC-009", day, "PG", "TRIM"),
                            encoding="utf-8")
        current = "DEC-20260312-090000"
        (self.decisions / f"{current}.md").write_text(entry(current, day, "KO", "HOLD"), encoding="utf-8")
        fills = [(day, "BUY", "MCD", "MCD"), (day, "SELL", "PG", "PG")]
        report = adherence.build(adherence.load_entries(self.log, self.decisions), fills)
        actual = [(r["id"], r["ticker"], r["stance"], r["class"])
                  for rows in report["entries"].values() for r in rows]
        self.assertCountEqual(actual, [("DEC-009", "MCD", "BUY", "followed"), ("DEC-009", "PG", "TRIM", "followed"),
                                      (current, "KO", "HOLD", "consistent_inaction")])

    def test_ledger_values_each_same_day_block_on_its_own_lots_sale_marks_and_overrides(self):
        day = "2026-03-12"
        self.log.write_text(entry("DEC-009", day, "MCD", "BUY", "- Review-by: 2026-05-01\n")
                            + entry("DEC-009", day, "PG", "TRIM", "- Review-by: 2026-06-01\n"), encoding="utf-8")

        def fill(n, date, ticker, side, size, net):
            return {**order(date, ticker, side), "trade_id": n, "order_id": n, "size": size, "currency": "GBP",
                    "net_amount": net, "net_gbp": net, "commission": 0.0, "realized_pnl": 0.0}

        trades = pd.DataFrame([fill(1, "2026-03-13", "MCD", "BUY", 10, 1000),   # follows the MCD block
                               fill(2, "2026-03-13", "PG", "BUY", 10, 1000),    # against the PG block
                               fill(3, "2026-03-16", "PG", "SELL", 4, 480),     # follows the PG block
                               fill(4, "2026-03-17", "MCD", "SELL", 4, 360)])   # against the MCD block
        positions = pd.DataFrame([{"date": "2026-06-30", "symbol": "MCD", "qty": 6.0, "value_gbp": 660.0},
                                  {"date": "2026-06-30", "symbol": "PG", "qty": 6.0, "value_gbp": 540.0}])
        # The two Review-by dates carry different closes, so a sale marked at the other block's date shows.
        marks = {t: pd.Series(px, index=pd.to_datetime(["2026-05-01", "2026-06-01"]))
                 for t, px in {"MCD": [80.0, 110.0], "PG": [130.0, 100.0]}.items()}
        report = decision_ledger.build(
            adherence.load_entries(self.log, self.decisions), trades,
            pd.DataFrame({"date": ["2026-03-01"], "nav_gbp": [100000.0]}), positions, asof="2026-06-30", splits={},
            marks_fn=lambda ticker, start, end: marks[ticker])
        # In bps of 100,000. MCD: 4 * (90 - 100) realised, 6 * (110 - 100) open. PG sale avoided 4 * (120 - 100).
        self.assertCountEqual(
            [(r["decision"], r["tickers"], r["realised_bps"], r["unrealised_bps"], r["sell_avoided_bps"])
             for r in report["decisions"]],
            [("DEC-009", ["MCD"], -4.0, 6.0, 0.0), ("DEC-009", ["PG"], 0.0, 0.0, 8.0)])
        # PG buy against TRIM: 4 * 20 - 6 * 10. MCD sale against BUY: minus 4 * (90 - 80).
        self.assertCountEqual(
            [(r["decision"], r["tickers"], r["buy_bps"], r["sell_bps"]) for r in report["overrides"]["decisions"]],
            [("DEC-009", ["MCD"], 0.0, -4.0), ("DEC-009", ["PG"], 2.0, 0.0)])

    def test_fill_tags_uses_the_latest_applicable_block_even_when_the_id_is_the_same(self):
        self.log.write_text(entry("DEC-010", "2026-03-12", "MCD", "BUY")
                            + entry("DEC-010", "2026-03-09", "MCD", "TRIM"), encoding="utf-8")
        orders = [order("2026-03-10", "MCD", "SELL"), order("2026-03-13", "MCD", "BUY")]
        report = fill_tags.build(fill_tags.load_entries(self.log, self.decisions), orders)
        self.assertEqual([(r["decision"], r["stance"], r["class"]) for r in report["orders"]],
                         [("DEC-010", "TRIM", "tagged"), ("DEC-010", "BUY", "tagged")])

    def test_fill_tags_does_not_reuse_another_blocks_trigger(self):
        self.log.write_text(entry("DEC-011", "2026-03-13", "MCD", "WAIT-FOR",
                                  "- Trigger: MCD close <= 285 USD -> BUY\n")
                            + entry("DEC-011", "2026-03-12", "MCD", "WAIT-FOR",
                                    "- Trigger: MCD close <= 295 USD -> BUY\n"), encoding="utf-8")
        closes = pd.Series([299.10, 298.60, 294.50],
                           index=pd.to_datetime(["2026-03-12", "2026-03-13", "2026-03-17"]))
        orders = [order("2026-03-18", "MCD", "BUY")]
        # Only the older block's trigger can extend its coverage past the original three-day window.
        report = fill_tags.build(decision_scoring.parse_log(self.log), orders, window_days=3,
                                 closes_fn=lambda ticker, start: closes.loc[pd.Timestamp(start):])
        actual, = report["orders"]
        self.assertEqual((actual["decision"], actual["class"], actual.get("trigger_fired")),
                         ("DEC-011", "tagged", True))

    def test_seat_value_indexes_each_linked_run_under_the_same_id(self):
        day = "2026-03-12"
        self.log.write_text(entry("DEC-012", day, "MCD", "BUY", f"- Link: theses/{day}-MCD/THESIS.md\n")
                            + entry("DEC-012", day, "PG", "TRIM", f"- Link: theses/{day}-PG/THESIS.md\n"),
                            encoding="utf-8")
        self.assertEqual(seat_value.load_decisions(self.log, self.decisions),
                         {f"{day}-MCD": {"id": "DEC-012", "token": "BUY"},
                          f"{day}-PG": {"id": "DEC-012", "token": "TRIM"}})


if __name__ == "__main__":
    unittest.main()
