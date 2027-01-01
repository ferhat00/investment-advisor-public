"""Offline tests for decision records the sweep and the digest cannot parse in full (decision_review.unparsed_levels).

Intent (requested change): the price stop of an open decision whose Trigger or Kill line does not parse, or which
has no Outcome line, is evaluated or listed as unchecked. It was left out of both outputs without a word.
Entries are invented, in the forms such lines were written in; the closes are CLX on Yahoo, read 2027-01-01.
Run: python tests/test_unparsed_lines.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import decision_review as dr  # noqa: E402

CLX = pd.Series([109.17, 104.45, 104.67, 103.70, 105.84, 103.88, 104.24, 102.74, 101.58],
                index=pd.to_datetime(["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
                                      "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]))
ASOF = "2026-12-31"
TWO_STOPS = "CLX weekly close < 106 USD -> EXIT review; close < 102 USD -> EXIT residual entirely"
UPSIDE = "CLX close >= 120 USD without a raised guide, a buyback or a new contract -> trim residual to 0-1 shares"
ADD_BACK = "CLX daily close <= 104.50 USD AND net debt <= 2.5 USDbn with the dividend kept -> ADD back, staged"


def closes_fn(ticker, start):
    return {"CLX": CLX}[ticker].loc[start.isoformat():]


class UnparsedLines(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.decisions = Path(tmp.name) / "decisions"
        self.decisions.mkdir()

    def write(self, dec_id, *lines, review="2027-03-18"):
        d = f"{dec_id[4:8]}-{dec_id[8:10]}-{dec_id[10:12]}"
        (self.decisions / f"{dec_id}.md").write_text(
            "\n".join([f"### {dec_id} — {d} — Clorox (thesis)", "- Ticker(s): CLX", "- Ref-price: $109.17 USD",
                       "- Stance: TRIM / hold 2 shares, no adds", f"- Review-by: {review}", *lines, ""]),
            encoding="utf-8")

    def sweep(self):
        res = dr.sweep(self.decisions, ASOF, closes_fn=closes_fn)
        return res, {r["id"]: r for r in res["entries"]}

    def digest(self, **kw):
        return dr.digest(self.decisions, ASOF, closes_fn=closes_fn, **kw)

    def test_levels_are_evaluated_with_no_outcome_line(self):
        dec = "DEC-20261218-090001"
        self.write(dec, f"- Trigger: {ADD_BACK}", f"- Kill: {TWO_STOPS}", f"- Kill: {UPSIDE}")

        row = self.sweep()[1][dec]
        self.assertEqual([(k["status"], x["line"], x["first_date"], x["close"])
                          for k in row["kill_levels"] for x in k["levels"]],
                         [("reached", "CLX weekly-close < 106 USD", "2026-12-24", 105.84),
                          ("reached", "CLX close < 102 USD", "2026-12-31", 101.58),
                          ("clear", "CLX close >= 120 USD", None, None)])
        self.assertEqual([(x["line"], x["first_date"], x["close"]) for x in row["levels"]],
                         [("CLX close <= 104.5 USD", "2026-12-21", 104.45)])
        # the rest of each line holds conditions no price can confirm, so never `killed`
        self.assertEqual((row["proposed_outcome"], row["unchecked"]), ("kill-hit-unconfirmed", []))

        d = self.digest(since="2026-12-30")
        self.assertEqual([(r["id"], r["levels"][0]["line"], r["new"]) for r in d["kill_hit_unconfirmed"]],
                         [(dec, "CLX weekly-close < 106 USD", False), (dec, "CLX close < 102 USD", True)])
        self.assertEqual([(r["id"], r["line"], r["first_date"]) for r in d["fired_prose"]],
                         [(dec, "CLX close <= 104.5 USD", "2026-12-21")])
        self.assertEqual((d["stop_hit"], d["fired"], d["unchecked"]), ([], [], []))
        md = dr.render_digest_md(d)
        self.assertIn(f"CLX close < 102 USD on 2026-12-31 at 101.58; Kill line that does not parse: {TWO_STOPS}", md)
        self.assertIn("| line that does not parse | 2026-12-21 |", md)

    def test_a_kill_line_is_reported_once_and_after_review_by_unlike_the_kill_sentence(self):
        sentence = "- Kill / invalidation: Daily close below $102 -> EXIT; or a daily close below $104"
        kill = "- Kill: CLX daily-close < 102 USD (once filled) -> EXIT starter entirely"
        current, lapsed = "DEC-20261218-090001", "DEC-20261218-090002"
        self.write(current, kill, sentence, "- Outcome: open")
        self.write(lapsed, kill, sentence, "- Outcome: open", review="2026-12-30")
        hits = [(r["id"], r["levels"][0]["line"]) for r in self.digest()["kill_hit_unconfirmed"]]
        self.assertCountEqual(hits, [(current, "CLX close < 102 USD"), (current, "CLX close < 104 USD"),
                                     (lapsed, "CLX close < 102 USD")])

    def test_what_cannot_be_read_is_listed_as_unchecked(self):
        odd, bare, closed = "DEC-20261218-090001", "DEC-20261230-090002", "DEC-20261218-090003"
        headless = "DEC-20261218-090004"
        self.write(odd, "- Kill: EXIT if the turnaround stalls", "- Kill: event: Q2 print 2027-02-30, margin < 43%",
                   "- Kill: CLX close < 90 USD -> EXIT; XLP under 70 -> EXIT review", "- Outcome: open")
        self.write(bare, "", "| Stop | Exit if the merger agreement is terminated or the discount widens past 35%. |")
        self.write(closed, "- Kill: EXIT if the turnaround stalls", "- Outcome: killed - sold")
        (self.decisions / f"{headless}.md").write_text(
            f"# {headless} — Clorox\n\n- **Hard stop:** daily close below $90.00 -> exit.\n", encoding="utf-8")

        want = [(odd, "kill", "EXIT if the turnaround stalls", False),
                (odd, "kill", "event: Q2 print 2027-02-30, margin < 43%", False),
                (odd, "kill", "XLP under 70 -> EXIT review", False),
                (bare, "entry", "no Outcome line, Kill line or Kill / invalidation sentence", True),
                (headless, "file", f"{headless} — Clorox", False)]
        d = self.digest(since="2026-12-30")
        self.assertCountEqual([(x["id"], x["kind"], x["line"], x["new"]) for x in d["unchecked"]], want)
        # a fault in the record is not a failed fetch, which is what fails the daily job
        self.assertFalse(any(x["fetch_failure"] for x in d["unchecked"]))

        res, rows = self.sweep()
        self.assertCountEqual([(i, x["kind"], x["line"]) for i, r in rows.items() for x in r["unchecked"]]
                              + [(x["id"], x["kind"], x["line"]) for x in res["unread_files"]],
                              [w[:3] for w in want])


if __name__ == "__main__":
    unittest.main()
