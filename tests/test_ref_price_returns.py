"""A return that starts from a typed Ref-price counts dividends, as its benchmark does.

Intent: the scorecard, the hit rate and prior context divided a dividend-adjusted close by the price someone typed, so
each later dividend lowered the decision's return while the benchmark kept its own. One helper
(decision_scoring.ref_price_basis) now returns the common session, the normalised start and the reason for all three;
the scorecard uses the same helper, so a quote typed before a later split is graded on the split basis there too.

Prices are Yahoo's saved answers for June 2024 (tests/fixtures/yahoo_chart). VOD.L closed at 76.5p on 3 June, traded
between 75.92p and 77.08p that day, closed at 76.64p on 5 June, went ex a 3.7899p dividend on 6 June and closed at 68.96p
on 14 June. NVDA traded between $1,120 and $1,150 on 3 June, split 10 for 1 on 10 June, went ex $0.01 on 11 June from a
121.79 close and closed at 131.88 on 14 June. The entries are invented in the log's form.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from test_price_fallback import NO_RETRY, Patch, _raise, _YfinanceDown  # noqa: E402
from test_traded_levels import entry, logged, yahoo  # noqa: E402
import common  # noqa: E402
import decision_scoring as ds  # noqa: E402
import prior_context as pc  # noqa: E402
import scorecard as sc  # noqa: E402

BEFORE_DIVIDEND, AFTER_DIVIDEND = "2024-06-05", "2024-06-14"
NO_TRADED_CLOSES = _raise(ValueError("staged IBKR bars hold dividend-adjusted prices only; re-stage them"))


def vodafone(ref, *lines):
    return entry(*lines, stance="BUY 1%").replace("- Ref-price: 76.5 GBp", f"- Ref-price: {ref} GBp")


def nvidia(ref):
    return vodafone(ref).replace("VOD.L", "NVDA").replace(" GBp", " USD")


def hit_rate(text, asof=AFTER_DIVIDEND):
    with logged(text) as (_, log):
        e = ds.parse_log(log)[0]
        ds.score_entry(e, [], asof)
        return e


def scorecard(text, asof=AFTER_DIVIDEND):
    with logged(text) as (_, log), Patch(sc, to_base_prices=lambda s, *a, **k: s):
        return sc.build(log, asof)["entries"][0]


def prior(text, asof=AFTER_DIVIDEND, ticker="VOD.L"):
    with logged(text) as (ddir, log):
        return pc.prior_context(ticker, asof=asof, ddir=ddir, log=log, theses=ddir)["decisions"][0]


class RefPriceReturns(unittest.TestCase):
    def setUp(self):
        for ctx in (_YfinanceDown(), Patch(common.urllib.request, urlopen=yahoo), Patch(common, **NO_RETRY)):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)

    def test_the_dividend_is_in_the_return_from_the_typed_price(self):
        # 68.96 / (76.2 x (1 - 3.7899 / 76.64)) - 1. Without the dividend it is 68.96 / 76.2 - 1 = -9.50.
        text = vodafone("76.2")
        self.assertEqual(hit_rate(text)["pct_move_since_ref"], -4.79)
        self.assertEqual(prior(text)["move_since_pct"], -4.79)
        row = scorecard(text)
        self.assertEqual((row["start_price_source"], row["return_gbp_pct"]), ("ref_price", -4.79))

    def test_a_dividend_after_the_score_date_does_not_move_the_return(self):
        # 76.64 / 76.2 - 1; the adjusted close of 5 June, 72.85, over the typed price is -4.40.
        text = vodafone("76.2")
        self.assertEqual(hit_rate(text, BEFORE_DIVIDEND)["pct_move_since_ref"], 0.58)
        self.assertEqual(prior(text, BEFORE_DIVIDEND)["move_since_pct"], 0.58)
        self.assertEqual(scorecard(text, BEFORE_DIVIDEND)["return_gbp_pct"], 0.58)

    def test_a_name_measured_against_itself_has_no_excess(self):
        text = vodafone("76.5", "- Benchmark: VOD.L")
        scored, row = hit_rate(text), scorecard(text)
        self.assertEqual((scored["benchmark_move_pct"], scored["excess_move_pct"]), (-5.17, 0.0))
        self.assertEqual((row["benchmark_entry_return_gbp_pct"], row["excess_entry_pct"]), (-5.17, 0.0))

    def test_the_helper_returns_the_common_session_normalised_start_and_reason(self):
        vod_hist, vod_traded = common.yf_history("VOD.L", "1mo"), common.traded_history("VOD.L", "1mo")
        session, start, reason = ds.ref_price_basis(76.2, vod_hist["Close"], vod_traded["Close"], "2024-06-03",
                                                    vod_hist.get("Stock Splits"))
        self.assertEqual((str(session.date()), reason), ("2024-06-03", "matched"))
        self.assertAlmostEqual(start, 76.2 * (1 - 3.7899 / 76.64), places=4)  # 72.4319
        nvda_hist, nvda_traded = common.yf_history("NVDA", "1mo"), common.traded_history("NVDA", "1mo")
        session, start, reason = ds.ref_price_basis(1140, nvda_hist["Close"], nvda_traded["Close"], "2024-06-03",
                                                    nvda_hist.get("Stock Splits"))
        self.assertEqual((str(session.date()), reason), ("2024-06-03", "split"))
        self.assertAlmostEqual(start, 113.4945, places=4)  # 1140 / 10 x 114.490036 / 115.0
        early = ds.ref_price_basis(76.2, vod_hist["Close"], vod_traded["Close"], "2024-05-31",
                                   vod_hist.get("Stock Splits"))
        self.assertEqual((str(early[0].date()), early[2]), ("2024-06-03", "first-session"))
        self.assertAlmostEqual(early[1], 72.4319, places=4)
        self.assertEqual(ds.ref_price_basis(76.2, vod_hist["Close"].iloc[:0], vod_traded["Close"], "2024-06-03"),
                         (None, None, "no-session"))

    def test_the_typed_price_is_checked_against_the_close_that_traded(self):
        # 80p is 4.6% from the 76.5p close and 10% from the 72.72p the dividend adjusts it to; 72.4p is 5.4% from the
        # close and 0.4% from the adjusted one. The limit is 5%.
        vod_hist, vod_traded = common.yf_history("VOD.L", "1mo"), common.traded_history("VOD.L", "1mo")
        for ref, start, reason in (("80", "ref_price", "matched"), ("72.4", "entry_close", "drift")):
            with self.subTest(ref):
                scored = hit_rate(vodafone(ref))
                self.assertEqual("ref_price_flag" in scored, start == "entry_close")
                self.assertEqual((scored["entry_close"], scored["last_close"]), (76.5, 68.96))
                self.assertEqual(scorecard(vodafone(ref))["start_price_source"], start)
                session, normalised, why = ds.ref_price_basis(float(ref), vod_hist["Close"],
                                                              vod_traded["Close"], "2024-06-03",
                                                              vod_hist.get("Stock Splits"))
                self.assertEqual((str(session.date()), why), ("2024-06-03", reason))
                self.assertAlmostEqual(normalised, float(ref) * (1 - 3.7899 / 76.64), places=4)

    def test_a_later_split_puts_the_scorecard_on_the_split_basis_like_the_scorer_and_prior_context(self):
        # Source: the invented NVDA 10-for-1 split of 2024-06-03 in the Yahoo fixture, the 1140 Ref-price typed
        # before it and the 2024-06-03 close that traded (115.0) with its dividend-adjusted close (114.490036).
        # The helper divides the typed price by 10 and lowers it by the session's adjusted/traded ratio, so the
        # scorecard's start is 1140 / 10 x 114.490036 / 115.0 and its return 131.305969 / that start - 1 = 15.69%,
        # the same figure the scorer and prior context give.
        text = nvidia("1140")
        self.assertEqual(prior(text, ticker="NVDA")["move_since_pct"], 15.69)
        self.assertEqual(hit_rate(text)["pct_move_since_ref"], 15.69)
        row = scorecard(text)
        self.assertEqual(row["start_price_source"], "ref_price")
        self.assertAlmostEqual(row["return_gbp_pct"], 131.305969 / (1140 / 10 * 114.490036 / 115.0) * 100 - 100, places=2)
        self.assertFalse(any("differs" in gap for gap in row["gaps"]), row["gaps"])

    def test_without_traded_closes_no_return_mixes_the_two_bases(self):
        text = vodafone("76.2")
        with Patch(ds, traded_history=NO_TRADED_CLOSES), Patch(pc, traded_history=NO_TRADED_CLOSES), \
                Patch(sc, traded_history=NO_TRADED_CLOSES):
            scored, before, row = hit_rate(text), prior(text), scorecard(text)
        self.assertEqual((scored["scoring"], scored.get("pct_move_since_ref")), ("skipped", None))
        self.assertIn("no traded closes for VOD.L", scored["gap"])
        self.assertEqual((before["move_since_pct"], before["gap"]), (None, "price fetch failed"))
        # From the entry-date close, dividend-adjusted at both ends: 68.96 / 72.72 - 1.
        self.assertEqual((row["start_price_source"], row["return_gbp_pct"]), ("entry_close", -5.17))
        self.assertIn("ref_price: no traded close for VOD.L on the entry date; entry close used", row["gaps"])


if __name__ == "__main__":
    unittest.main()
