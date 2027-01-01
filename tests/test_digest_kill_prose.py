"""Watcher requirement: check price and macro levels in kill prose through the review date."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import decision_review as dr
from served_prices import quoted

DATES = pd.bdate_range("2024-04-08", "2024-04-19")
# FRED DGS10 and VIXCLS, 8–19 April 2024. VIXCLS is the CBOE's published closing value.
MARKET = {
    "FRED:DGS10": pd.Series([4.42, 4.36, 4.55, 4.56, 4.50, 4.63, 4.67, 4.59, 4.64, 4.62], index=DATES),
    "^VIX": pd.Series([15.19, 14.98, 15.80, 14.91, 17.31, 19.23, 18.40, 18.21, 18.00, 18.71], index=DATES),
}

# Yahoo closes of two London lines it quotes in pounds: SEML.L, 8-22 April 2025, and VGOV.L, 12-22 May 2025.
POUND_LINES = {
    "SEML.L": pd.Series([33.29, 32.95, 33.01, 32.82, 32.86, 32.75, 32.91, 32.98, 32.77], index=pd.to_datetime(
        ["2025-04-08", "2025-04-09", "2025-04-10", "2025-04-11", "2025-04-14", "2025-04-15", "2025-04-16",
         "2025-04-17", "2025-04-22"])),
    "VGOV.L": pd.Series([15.9425, 15.9238, 15.835, 15.905, 15.95, 15.9125, 15.88, 15.785, 15.7125],
                        index=pd.bdate_range("2025-05-12", "2025-05-22")),
}


def entry(dec_id, date, kill, review=None, outcome="open"):
    review_line = f"- Review-by: {review}\n" if review else ""
    return (f"### {dec_id} — {date} — Monitor volatility and rates (macro)\n"
            f"- Ticker(s): SPY\n- Stance: WATCH\n{review_line}- Kill / invalidation: {kill}\n- Outcome: {outcome}\n")


class WatchKillProse(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.decisions = self.root / "decisions"
        self.decisions.mkdir()

    def write(self, dec_id, date, kill, review=None, outcome="open"):
        (self.decisions / f"{dec_id}.md").write_text(entry(dec_id, date, kill, review, outcome), encoding="utf-8")

    def test_due_and_future_decisions_report_unconfirmed_hits_with_the_existing_notification_window(self):
        due = "DEC-20240409-090000"
        lapsed = "DEC-20240409-100000"
        kill = "VIX weekly close above 17 with US 10y yield above 4.6%"
        self.write(due, "2024-04-09", kill, "2024-04-19")
        self.write(lapsed, "2024-04-09", kill, "2024-04-18")
        self.write("DEC-20240410-090000", "2024-04-10", kill, "2024-04-30", outcome="closed-right")
        self.write("DEC-20240410-100000", "2024-04-10", "US 10y yield above 4.4%", "2024-04-30")
        log = self.root / "DECISION_LOG.md"
        log.write_text(entry("DEC-004", "2024-04-08", "US 10y yield above 4.4%", "2024-04-30"), encoding="utf-8")
        fetches = []

        def history(ticker, start):
            fetches.append((ticker, start.isoformat()))
            return MARKET[ticker].loc[start.isoformat():]

        d = dr.digest(self.decisions, "2024-04-19", log=log, closes_fn=history, since="2024-04-15")
        self.assertCountEqual(
            [(r["id"], r["first_date"], r["new"], [(x["line"], x["first_date"], x["close"]) for x in r["levels"]])
             for r in d.get("kill_hit_unconfirmed", [])],
            [(due, "2024-04-15", True, [("VIX weekly-close > 17", "2024-04-12", 17.31),
                                        ("US 10y yield close > 4.6%", "2024-04-15", 4.63)]),
             ("DEC-004", "2024-04-10", False, [("US 10y yield close > 4.4%", "2024-04-10", 4.55)])],
        )
        self.assertCountEqual(fetches, [("^VIX", "2024-04-09"), ("FRED:DGS10", "2024-04-08")])
        self.assertEqual((d["actionable"], d["actionable_new"], d["stop_hit"], d["plan_cancel"]), (2, 1, [], []))
        self.assertEqual({r["id"]: r["proposed_outcome"] for r in d["lapsed"]}[lapsed], "kill-hit-unconfirmed")
        md = dr.render_digest_md(d)
        self.assertIn(f"| NEW | {due} | SPY | WATCH | VIX weekly-close > 17 on 2024-04-12 at 17.31", md)
        self.assertIn("Read the rest of the kill sentence before acting.", md)

    def test_unchecked_prose_uses_the_existing_cli_failure_signal_for_missing_data_only(self):
        self.write("DEC-20240408-090000", "2024-04-08", "10y gilt yield above 4%")
        output = self.root / "watch.json"
        markdown = self.root / "watch.md"
        argv = ["decision_review.py", "digest", "--dir", str(self.decisions), "--asof", "2024-04-19",
                "--no-legacy", "--no-fills", "--fail-on-unchecked", "--out", str(output), "--md", str(markdown)]

        def cli(expect_failure):
            with (patch.object(sys, "argv", argv), patch.object(dr, "fred", side_effect=TimeoutError("FRED timed out")),
                  redirect_stdout(io.StringIO())):
                if expect_failure:
                    with self.assertRaises(SystemExit) as raised:
                        dr.main()
                    self.assertEqual(raised.exception.code, 2)
                else:
                    dr.main()
            return json.loads(output.read_text(encoding="utf-8"))["unchecked"]

        rows = cli(expect_failure=False)
        self.assertEqual([(x["reason"], x["fetch_failure"]) for x in rows],
                         [("no daily source for non-US government yield", False)])
        self.write("DEC-20240408-100000", "2024-04-08", "US 10y yield above 4.6%", "2024-04-30")
        rows = cli(expect_failure=True)
        self.assertEqual([x["line"] for x in rows if x["fetch_failure"]], ["US 10y yield close > 4.6%"])
        self.assertIn("no price data for FRED:DGS10", markdown.read_text(encoding="utf-8"))


class WatchPoundQuotedLondonLines(unittest.TestCase):
    """A stop on a London line Yahoo quotes in pounds is watched: every .L line was taken to quote in pence, so a
    level in pounds went unread, and one in pence, which the log check asked for, sat 100x above the price."""

    def watch(self, ticker, date, asof, *lines):
        dec_id = f"DEC-{date.replace('-', '')}-090000"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / f"{dec_id}.md").write_text(
                f"### {dec_id} — {date} — Hold a London ETF (thesis)\n- Ticker(s): {ticker}\n- Stance: HOLD\n"
                "- Review-by: 2025-12-31\n" + "".join(f"- {x}\n" for x in lines) + "- Outcome: open\n", encoding="utf-8")
            closes = lambda tk, start: quoted(POUND_LINES[tk], "GBP")
            return (dr.sweep(tmp, asof, closes_fn=closes, include_all=True)["entries"][0],
                    dr.digest(tmp, asof, closes_fn=closes))

    def test_a_kill_sentence_in_pounds(self):
        kill = "Kill / invalidation: SEML daily close < £32.80"
        row, d = self.watch("SEML.L", "2025-04-08", "2025-04-14", kill)
        level = row["kill_levels"][0]["levels"][0]
        self.assertEqual((row["kill_levels"][0]["status"], level["line"], level["last_close"]),
                         ("clear", "SEML.L close < 32.8 GBP", 32.86))
        self.assertEqual((d["kill_hit_unconfirmed"], d["unchecked"]), ([], []))

        row, d = self.watch("SEML.L", "2025-04-08", "2025-04-22", kill)
        self.assertEqual(row["proposed_outcome"], "kill-hit-unconfirmed")
        self.assertEqual([(x["line"], x["first_date"], x["close"]) for x in d["kill_hit_unconfirmed"][0]["levels"]],
                         [("SEML.L close < 32.8 GBP", "2025-04-15", 32.75)])

    def test_a_kill_line_in_pence(self):
        kill = ("Kill: VGOV.L close < 1580 GBp", "Kill / invalidation: Daily close below 15.80 GBP")
        row, d = self.watch("VGOV.L", "2025-05-12", "2025-05-20", *kill)
        self.assertEqual((row["proposed_outcome"], row["kill_levels"], d["stop_hit"]), ("open", [], []))

        row, d = self.watch("VGOV.L", "2025-05-12", "2025-05-22", *kill)
        self.assertEqual(row["proposed_outcome"], "killed")
        self.assertEqual([(x["line"], x["first_date"], x["close"]) for x in d["stop_hit"]],
                         [("VGOV.L close < 1580 GBp", "2025-05-21", 15.785)])


if __name__ == "__main__":
    unittest.main()
