"""Levels are read against the prices that traded; returns keep dividend-adjusted prices.

Intent: people write Trigger, Kill, Stance, scenario and fair-value levels in the prices they saw, and a later
dividend lowers every earlier dividend-adjusted close, so a level could read as reached where it never traded.

Yahoo's saved answer for VOD.L, 3 to 14 June 2024, stands in for the network. Its closes in pence are 76.5,
76.84 and 76.64, then 72.2 on 6 June, the ex-dividend date of 3.7899p, 71.52, 70.88, 70.1, 69, 68.7 and 68.96. The
dividend takes the first three to 72.72, 73.04 and 72.85 when adjusted. The entries are invented in the log's form.
"""
import contextlib
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from test_price_fallback import (NO_RETRY, Patch, YAHOO_CHART, _raise, _saved_chart, _yahoo_answering,  # noqa: E402
                                 _YfinanceDown)
import common  # noqa: E402
import decision_review as dr  # noqa: E402
import ibkr_prices  # noqa: E402
import scorecard as sc  # noqa: E402


def yahoo(req, timeout=30):
    """Yahoo's chart endpoint, answering for the saved symbols only."""
    symbol = urllib.parse.unquote(urllib.parse.urlsplit(req.full_url).path.rsplit("/", 1)[1])
    saved = f"{symbol}_2024-06_1d.json"
    if not (Path(YAHOO_CHART) / saved).is_file():
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", None, None)
    return _yahoo_answering(_saved_chart(saved))(req)


def closes(history, ticker):
    return {str(d.date()): round(float(c), 2) for d, c in history(ticker, "1mo")["Close"].items()}


def entry(*lines, stance="WAIT-FOR a lower price", kill="none written", review="2024-06-28"):
    return "\n".join(["### DEC-20240603-090000 — 2024-06-03 — Vodafone (thesis)", "- Ticker(s): VOD.L",
                      "- Ref-price: 76.5 GBp", f"- Stance: {stance}", f"- Review-by: {review}", *lines,
                      f"- Kill / invalidation: {kill}", "- Outcome: open", ""])


@contextlib.contextmanager
def logged(text):
    with tempfile.TemporaryDirectory() as tmp:
        ddir, log = Path(tmp) / "decisions", Path(tmp) / "DECISION_LOG.md"
        ddir.mkdir()
        (ddir / "DEC-20240603-090000.md").write_text(text, encoding="utf-8")
        log.write_text("# legacy\n", encoding="utf-8")
        yield str(ddir), str(log)


def sweep(text, asof="2024-06-14"):
    with logged(text) as (ddir, _):
        return dr.sweep(ddir, asof, include_all=True)["entries"][0]


def hits(items):
    return [(x["fired"], x["first_date"], x["close"]) for x in items]


class TradedLevels(unittest.TestCase):
    def setUp(self):
        for ctx in (_YfinanceDown(), Patch(common.urllib.request, urlopen=yahoo), Patch(common, **NO_RETRY)):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)

    def test_traded_history_leaves_dividends_out_and_keeps_splits(self):
        days = ("2024-06-04", "2024-06-05", "2024-06-06")
        chart_only = Patch(common, _yf_leg=_raise(ConnectionResetError("TLS reset by the egress proxy")))
        for leg, served in (("yfinance", contextlib.nullcontext()), ("yahoo_chart", chart_only)):
            with self.subTest(leg), served:
                self.assertEqual(common.traded_history("VOD.L", "1mo").attrs["price_source"], leg)
                traded, adjusted = closes(common.traded_history, "VOD.L"), closes(common.yf_history, "VOD.L")
                self.assertEqual([traded[d] for d in days], [76.84, 76.64, 72.2])
                self.assertEqual([adjusted[d] for d in days], [73.04, 72.85, 72.2])
                # NVDA closed at 1208.88 on 7 June, the last session before its 10-for-1 split.
                self.assertEqual(closes(common.traded_history, "NVDA")["2024-06-07"], 120.89)
                self.assertEqual(closes(common.yf_history, "NVDA")["2024-06-07"], 120.35)

    def test_traded_closes_are_written_as_quoted(self):
        # Yahoo sends 76.84 as the 32-bit float 76.83999633789062, which is below a level of 76.84.
        self.assertEqual(common.traded_history("VOD.L", "1mo")["Close"].tolist(),
                         [76.5, 76.84, 76.64, 72.2, 71.52, 70.88, 70.1, 69.0, 68.7, 68.96])

    def test_staged_ibkr_bars_serve_both_prices(self):
        """The same sessions and dividend in the connector's answer, which quotes London in pounds."""
        pounds = [0.765, 0.7684, 0.7664, 0.722]
        ibkr_prices.ingest("VOD.L", {
            "time": [f"2024-06-0{d}T07:00:00Z" for d in (3, 4, 5, 6)], "open": pounds, "high": pounds,
            "low": pounds, "close": pounds, "volume": [1e6] * 4,
            "corp_actions": [{"type": "CashDividends", "date": "20240606", "value": "0.037899", "currency": "GBP"}],
        }, yahoo_units="GBp")
        path = Path(common.ibkr_prices_file("VOD.L"))
        self.addCleanup(path.unlink)
        no_yahoo = Patch(common, _yf_leg=lambda *a: None, _yahoo_chart_fallback=_raise(ValueError("No price data")),
                         _openbb_leg=lambda *a: None)
        with no_yahoo, patch.dict("os.environ", IC_IBKR_STAGED_MAX_AGE_DAYS="100000"):
            self.assertEqual(list(closes(common.traded_history, "VOD.L").values()), [76.5, 76.84, 76.64, 72.2])
            self.assertEqual(list(closes(common.yf_history, "VOD.L").values()), [72.72, 73.04, 72.85, 72.2])
            rec = json.loads(path.read_text(encoding="utf-8"))
            del rec["traded_bars"]  # a file staged before they were kept
            path.write_text(json.dumps(rec), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "re-stage them"):
                common.traded_history("VOD.L", "1mo")

    def test_sweep_fires_a_trigger_on_the_day_it_traded(self):
        text = entry("- Trigger: VOD.L close <= 73 GBp -> BUY")
        self.assertEqual(hits(sweep(text, "2024-06-05")["triggers"]), [(False, None, None)])
        self.assertEqual(hits(sweep(text)["triggers"]), [(True, "2024-06-06", 72.2)])

    def test_sweep_fires_a_kill_the_dividend_would_hide(self):
        self.assertEqual(hits(sweep(entry("- Kill: VOD.L close >= 76.84 GBp"))["kills"]), [(True, "2024-06-04", 76.84)])

    def test_sweep_reads_levels_in_prose_at_the_price_that_traded(self):
        row = sweep(entry(stance="WAIT-FOR <=73p", kill="The wait is wrong on a close above 76.7p."))
        self.assertEqual(hits(row["levels"]), [(True, "2024-06-06", 72.2)])
        self.assertEqual([hits(k["levels"]) for k in row["kill_levels"]], [[(True, "2024-06-04", 76.84)]])

    def test_digest_fires_a_trigger_on_the_day_it_traded(self):
        with logged(entry("- Trigger: VOD.L close <= 73 GBp -> BUY")) as (ddir, log):
            before, after = (dr.digest(ddir, day, log=log)["fired"] for day in ("2024-06-05", "2024-06-06"))
        self.assertEqual(before, [])
        self.assertEqual([(x["first_date"], x["close"]) for x in after], [("2024-06-06", 72.2)])

    def test_scorecard_reads_levels_as_traded_and_returns_with_the_dividend(self):
        lines = ("- Trigger: VOD.L close <= 73 GBp -> BUY", "- Fair-value: 75 / 77 / 80 GBp",
                 "- Scenarios: bull 84 (0.25) | base 77 (0.45) | bear 72.5 (0.30) GBp")

        def score(review):
            with logged(entry(*lines, review=review)) as (_, log), Patch(sc, to_base_prices=lambda s, *a, **k: s):
                return sc.build(log, "2024-06-14")["entries"][0]

        early, late = score("2024-06-05"), score("2024-06-14")
        self.assertFalse(early["wait_for"]["filled"])
        # The adjusted close, 72.85, is nearest the bear target and below the band.
        self.assertEqual((early["scenario"]["realised"], early["scenario"]["price"]), ("base", 76.64))
        self.assertTrue(early["fair_value"]["inside_band"])
        self.assertEqual(late["wait_for"]["first_fill"], "2024-06-06")
        # 68.96 / 72.72 - 1 with the dividend; the traded closes alone, 68.96 / 76.5 - 1, would say -9.86.
        self.assertEqual(late["return_gbp_pct"], -5.17)


if __name__ == "__main__":
    unittest.main()
