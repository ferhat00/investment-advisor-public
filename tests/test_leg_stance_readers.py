"""DEC-032 regression: ticker-led legacy calls stay attached to their own legs.

The example decision and orders are invented; price checks use the saved Yahoo closes.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))

import adherence as ad  # noqa: E402
import decision_review as dr  # noqa: E402
import decision_scoring as ds  # noqa: E402
import fill_tags as ft  # noqa: E402
import holdings_review as hr  # noqa: E402
import prior_context as pc  # noqa: E402
import seat_value as sv  # noqa: E402
import working_orders as wo  # noqa: E402
from served_prices import quoted  # noqa: E402

DAY, ASOF = "2024-06-03", "2024-06-07"
RUN = "2024-06-03-SCAN"
TICKERS = "NVDA, VOD.L, AIR.NZ, MSFT"
STANCE = ("VOD.L BUY-STAGED (small starter) · NVDA WATCH-FOR (sub-$117) · "
          "AIR.NZ WATCH-FOR (below 0.50 NZD after 2024-06-05)")
BLOCK = f"""### DEC-903 — {DAY} — Cross-market scan (thesis)
- Ticker(s): {TICKERS}
- Stance: {STANCE}
- Review-by: 2024-06-06
- Outcome: open
- Link: theses/{RUN}/
"""


def order(ticker, day=ASOF):
    return {"order_id": ticker, "trade_time": f"{day}T15:30:00Z", "symbol": ticker,
            "sec_type": "STK", "side": "BUY"}


def saved_closes(ticker, _start):
    path = HERE / "fixtures" / "yahoo_chart" / f"{ticker}_2024-06_1d.json"
    result = json.loads(path.read_text(encoding="utf-8"))["chart"]["result"][0]
    sessions = pd.to_datetime(result["timestamp"], unit="s", utc=True)
    sessions = sessions.tz_convert(result["meta"]["exchangeTimezoneName"]).normalize().tz_localize(None)
    prices = pd.Series(result["indicators"]["quote"][0]["close"], index=sessions)
    return quoted(prices, result["meta"]["currency"])


class LegStanceReaders(unittest.TestCase):
    def setUp(self):
        self.entry, = ds._parse_lines(BLOCK.splitlines())

    def test_fill_tags_isolate_wait_hits_and_ignore_unwritten_legs(self):
        out = ft.build([self.entry], [order(tk) for tk in ["AIR.NZ", "NVDA", "MSFT", "VOD.L"]],
                       closes_fn=saved_closes)
        self.assertEqual({o["ticker"]: (o["stance"], o["class"], o.get("trigger_fired", False))
                          for o in out["orders"]}, {
            "VOD.L": ("BUY", "tagged", False), "NVDA": ("WATCH-FOR", "tagged", True),
            "AIR.NZ": ("WATCH-FOR", "against", False), "MSFT": (None, "off_committee", False),
        })

    def test_adherence_counts_each_written_leg(self):
        fills = [(DAY, "BUY", "MSFT", "MSFT"), *[(ASOF, "BUY", t, t) for t in ("AIR.NZ", "NVDA", "VOD.L")]]
        out = ad.build([self.entry], fills, closes_fn=saved_closes)
        self.assertEqual({row["ticker"]: (cls, row["days_to_first_fill"])
                          for cls, rows in out["entries"].items() for row in rows}, {
            "VOD.L": ("followed", 4), "NVDA": ("followed", 4), "AIR.NZ": ("contradicted", 4),
        })

    def test_sweep_does_not_let_a_fill_on_a_watch_leg_satisfy_a_buy_leg(self):
        row = dr.evaluate_entry(self.entry, ASOF, saved_closes, book={"trades": [order("NVDA")], "through": ASOF})
        self.assertEqual(row["leg_stances"], {"VOD.L": "BUY", "NVDA": "WATCH-FOR", "AIR.NZ": "WATCH-FOR"})
        self.assertIsNone(row["stance"])
        self.assertIn("Stance calls for an order now (VOD.L BUY) and no fill on that ticker was found", row["reasons"])
        self.assertEqual(row["proposed_outcome"], "price-hit-unconfirmed")

    def test_sweep_expires_only_if_all_calls_can_lapse_ungraded(self):
        mixed = dict(self.entry, stance_raw="NVDA WATCH-FOR · VOD.L HOLD-CORE")
        all_waiting = dict(self.entry, stance_raw="NVDA WATCH-FOR · VOD.L WAIT-FOR")
        book = {"trades": [], "through": ASOF}
        self.assertEqual(dr.evaluate_entry(mixed, ASOF, saved_closes, book=book)["proposed_outcome"], "review")
        self.assertEqual(dr.evaluate_entry(all_waiting, ASOF, saved_closes, book=book)["proposed_outcome"], "expired")

    def test_digest_uses_own_stance_for_price_hits_and_plan_cancels(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "DECISION_LOG.md"
            log.write_text(BLOCK + "- Kill: NVDA close >= 122 USD\n- Kill: VOD.L close <= 73 GBp\n", encoding="utf-8")
            digest = dr.digest(Path(tmp) / "decisions", ASOF, log=log, closes_fn=saved_closes)
        self.assertEqual([(r["stance"], r["first_date"]) for r in digest["fired_prose"]],
                         [("WATCH-FOR", "2024-06-03")])
        self.assertEqual([(r["stance"], r["first_date"]) for r in digest["plan_cancel"]],
                         [("WATCH-FOR", "2024-06-05")])
        self.assertEqual([(r["stance"], r["first_date"]) for r in digest["stop_hit"]], [("BUY", "2024-06-06")])
        self.assertIn("VOD.L BUY · NVDA WATCH-FOR · AIR.NZ WATCH-FOR", dr.render_digest_md(digest))

    def test_holdings_and_prior_context_show_the_tickers_own_call(self):
        rows = [{"ticker": tk, "qty": 20, "weight": 0.05} for tk in ("AIR.NZ", "VOD.L", "MSFT")]
        register = hr.build({"rows": rows}, [self.entry], asof=ASOF)
        self.assertEqual({h["ticker"]: h["decision"]["stance"] for h in register["holdings"]},
                         {"AIR.NZ": "WATCH-FOR", "VOD.L": "BUY", "MSFT": None})
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "DECISION_LOG.md"
            log.write_text(BLOCK, encoding="utf-8")
            paths = {"ddir": Path(tmp) / "decisions", "log": log, "theses": tmp, "asof": ASOF, "prices": False}
            prior = pc.prior_context("NVDA", **paths)
            unnamed = pc.prior_context("MSFT", **paths)
        decision, = prior["decisions"]
        self.assertEqual((decision["stance"], decision["stance_text"]), ("WATCH-FOR", "WATCH-FOR (sub-$117)"))
        self.assertEqual(unnamed["decisions"], [])

    def test_working_orders_distinguish_hold_and_trim_legs(self):
        entry = dict(self.entry, stance_raw="VOD.L TRIM-TO-CAP · NVDA HOLD-CORE · AIR.NZ WATCH-FOR")
        holdings = [{"ticker": tk, "qty": 20} for tk in ("VOD.L", "AIR.NZ")]
        out = wo.reconcile(holdings, [entry], [], asof=ASOF)
        self.assertEqual({item["ticker"]: (item["stance"], item["status"]) for item in out["items"]}, {
            "VOD.L": ("TRIM", "held_with_open_sell_call"), "NVDA": ("HOLD", "not_held_against_hold"),
        })

    def test_seat_value_uses_the_report_prefix_not_the_first_leg_or_thesis_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports = root / "theses" / RUN / "reports"
            reports.mkdir(parents=True)
            for stem, stance in [("VOD.L-fundamental", "LONG"), ("NVDA-fundamental", "NEUTRAL"), ("technical", "LONG")]:
                (reports / f"{stem}.md").write_text(f"## VERDICT\nStance: {stance}\nConviction: 6\n", encoding="utf-8")
            (reports.parent / "THESIS.md").write_text("## CIO hard call\n**BUY**\n", encoding="utf-8")
            log = root / "DECISION_LOG.md"
            log.write_text(BLOCK, encoding="utf-8")
            out = sv.build(root / "theses", None, log, ASOF)
        self.assertEqual(out["final_decision_source"]["decision_entry"], 1)
        self.assertEqual((out["seats"]["fundamental"]["runs"], out["seats"]["fundamental"]["agree_rate"]), (2, 1.0))
        self.assertIsNone(out["seats"]["technical"]["agree_rate"])

    def test_digest_kill_prose_and_lapsed_waiting_legs_show_each_call(self):
        NL = chr(10)
        def block(dec_id, review, extra=""):
            return NL.join([
                f"### {dec_id} — {DAY} — Cross-market scan (thesis)",
                "- Ticker(s): NVDA, AIR.NZ",
                "- Stance: NVDA WATCH-FOR · AIR.NZ WATCH-FOR",
                f"- Review-by: {review}",
                extra.rstrip(NL),
                "- Outcome: open",
            ]) + NL
        log_text = (block("DEC-903", "2024-06-20", "- Kill / invalidation: NVDA close above 122 USD")
                    + block("DEC-904", "2024-06-06"))
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "DECISION_LOG.md"
            log.write_text(log_text, encoding="utf-8")
            digest = dr.digest(Path(tmp) / "decisions", ASOF, log=log, closes_fn=saved_closes)
        rows_md = dr.render_digest_md(digest)
        self.assertIn("| DEC-903 | NVDA, AIR.NZ | NVDA WATCH-FOR · AIR.NZ WATCH-FOR |", rows_md)
        lapsed_md = dr.render_lapsed_md(digest, {"entries": [
            {"id": "DEC-904", "tickers": "NVDA, AIR.NZ", "status": "scored"}]})
        row = next(line for line in lapsed_md.splitlines() if line.startswith("| DEC-904 |"))
        self.assertIn("| NVDA WATCH-FOR · AIR.NZ WATCH-FOR |", row)
        self.assertTrue(row.endswith("| expire or extend |"), row)

    def test_legacy_single_ticker_scorer_reports_legs_without_grading_a_basket(self):
        ds.score_entry(self.entry, [], asof=ASOF)
        self.assertEqual(self.entry["scoring"], "skipped")
        self.assertEqual(self.entry["leg_stances"]["NVDA"], "WATCH-FOR")
        self.assertIsNone(self.entry["stance"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
