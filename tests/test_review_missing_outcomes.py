"""Regression tests for closing incomplete decisions, watching standalone stops and warning on unparsed Kill levels.

The Markdown fixtures use Clorox in the affected record layouts; CLX closes are from test_unparsed_lines.
"""
import sys
import tempfile
import unittest
from pathlib import Path

from test_unparsed_lines import closes_fn, dr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from contract_check import check_forecasts  # noqa: E402

DEC = "DEC-20261218-090001"
STANDARD = f"### {DEC} — 2026-12-18 — Clorox (thesis)\n- Ticker(s): CLX\n- Stance: WAIT-FOR\n"
MEMO = f"# {DEC} — Clorox (NYSE: CLX)\n\n## CIO hard call\n"
HARD_STOP = "- **Hard stop once filled:** daily close below $102.00 → exit."
STOP_ROW = "| Stop | **Hard stop once filled: daily close <$102.00 → exit.** Re-enter on a close above $104.00. |"
CLOSE = "- Outcome: killed - daily close below $102.00"
ASOF = "2026-12-31"


class ReviewMissingOutcomes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / f"{DEC}.md"

    def write(self, text):
        self.path.write_bytes(text.encode("utf-8"))

    def contract(self, before, after):
        return check_forecasts([("M", f"decisions/{self.path.name}")], lambda _: before, lambda _: after)

    def test_close_adds_a_missing_outcome_without_changing_existing_bytes(self):
        for before, added in ((STANDARD + STOP_ROW + "\n", CLOSE + "\n"),
                              ((MEMO + HARD_STOP).replace("\n", "\r\n"), "\r\n" + CLOSE),
                              ((MEMO + HARD_STOP + "\n\n").replace("\n", "\r\n"), CLOSE + "\r\n")):
            with self.subTest(before=before):
                self.write(before)
                result = dr.close_entry(self.directory, DEC, CLOSE.removeprefix("- Outcome: "))
                self.assertIsNone(result["old"])
                self.assertEqual(self.path.read_bytes(), (before + added).encode("utf-8"))

    def test_contract_allows_one_missing_outcome_but_no_other_edit(self):
        before = MEMO + HARD_STOP + "\n"
        after = before + CLOSE + "\n"
        self.assertEqual(self.contract(before, after), [])
        self.assertTrue(self.contract(before, after.replace("$102.00 → exit", "$100.00 → exit")))
        self.assertTrue(self.contract(before, after + "- Outcome: open\n"))
        self.assertTrue(self.contract(after, before))
        self.assertTrue(self.contract(after, before + "- Outcome: open\n" + CLOSE + "\n"))

    def test_watch_explicit_stop_in_both_formats_until_closed(self):
        for before in (STANDARD + "- Review-by: 2026-12-30\n\n" + STOP_ROW, MEMO + HARD_STOP):
            with self.subTest(before=before):
                self.write(before + "\n")
                quiet = dr.sweep(self.directory, "2026-12-30", closes_fn=closes_fn)
                self.assertEqual([(r["id"], [k["status"] for k in r["kill_levels"]]) for r in quiet["entries"]],
                                 [(DEC, ["clear"])])
                sweep = dr.sweep(self.directory, ASOF, closes_fn=closes_fn)
                self.assertEqual([(r["id"], r["proposed_outcome"]) for r in sweep["entries"]],
                                 [(DEC, "kill-hit-unconfirmed")])
                self.assertEqual(sweep["unread_files"], [])
                digest = dr.digest(self.directory, ASOF, closes_fn=closes_fn)
                self.assertEqual([(r["id"], [(x["line"], x["first_date"], x["close"]) for x in r["levels"]])
                                  for r in digest["kill_hit_unconfirmed"]],
                                 [(DEC, [("CLX close < 102 USD", ASOF, 101.58)])])
                self.assertEqual((digest["stop_hit"], digest["plan_cancel"]), ([], []))
                dr.close_entry(self.directory, DEC, CLOSE.removeprefix("- Outcome: "))
                self.assertEqual(dr.sweep(self.directory, ASOF, closes_fn=closes_fn)["entries"], [])
                after = dr.digest(self.directory, ASOF, closes_fn=closes_fn)
                self.assertEqual((after["open_entries"], after["kill_hit_unconfirmed"], after["unchecked"]), (0, [], []))

    def test_near_unparsed_kill_is_unconfirmed_and_new_only_on_entering_range(self):
        line = "CLX close < 100 USD (once filled) -> EXIT; close < 101 USD after 2027-01-04 -> EXIT"
        self.write(STANDARD + f"- Review-by: 2026-12-30\n- Kill: {line}\n")
        d = dr.digest(self.directory, ASOF, closes_fn=closes_fn, since="2026-12-29")
        self.assertEqual([(r["id"], r["line"], r["last_close"], r["distance_pct"], r["kill_line"],
                           r["unconfirmed"], r["new"]) for r in d["near"]],
                         [(DEC, "CLX close < 100 USD", 101.58, 1.58, line, True, True)])
        self.assertEqual(d["actionable_new"], 1)
        self.assertIn("Kill line that does not parse (unconfirmed)", dr.render_digest_md(d))
        old = dr.digest(self.directory, ASOF, closes_fn=closes_fn, since="2026-12-30")
        self.assertEqual([r["new"] for r in old["near"]], [False])
        outside = dr.digest(self.directory, ASOF, closes_fn=closes_fn, near_pct=1)
        self.assertEqual(outside["near"], [])


if __name__ == "__main__":
    unittest.main()
