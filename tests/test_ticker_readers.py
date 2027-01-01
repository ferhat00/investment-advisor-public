"""Offline tests that each tool reads a decision's Ticker(s) line through decision_scoring.split_tickers.

Intent: decision_review, adherence, prior_context and fill_tags each split the line their own way, so
'AMD (NASDAQ, USD)' was three tickers to one tool and one to another, and the levels, fills and earlier decisions
of such an entry were missed. What split_tickers makes of a line is tests/test_scorecard.py's to own.
Entries are built in the decision-log format with invented prices, stances and fills. Some cases use real listings
for the existing symbol map; closes are Yahoo's, read 2026-12-31.
Run: python tests/test_ticker_readers.py
"""
import os
import shutil
import sys
import tempfile
from unittest.mock import patch

import pandas as pd

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import adherence as ad  # noqa: E402
from common import IBKR_YAHOO  # noqa: E402
import decision_review as dr  # noqa: E402
import decision_scoring as ds  # noqa: E402
import fill_tags as ft  # noqa: E402
import prior_context as pc  # noqa: E402
from served_prices import served_by_yahoo  # noqa: E402

FAILURES = []

TENCENT = "0700.HK, NNND"   # the Hong Kong line and its broker symbol
TENCENT_REF = "HK$424.5 (SEHK close 2026-11-01); NNND EUR47.70 (IBKR mark)"
TENCENT_STANCE = ("ADD via NNND: T1 <=HK$412 (EUR46.30) + T2 <=HK$384 (EUR43.15) or post-10-Dec gate <=HK$442; "
                  "stop weekly close <HK$356 (EUR40.00); conviction 5")
PEERED = "XMPL.T (ADR XMPLY); peers ASML AMAT LRCX KLAC 6857.T"
ASML_REF = "$1,800 USD / €1,570"   # on the bare 'ASML' the IBKR map reads as ASML.AS


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def text(dec_id, date, tickers, ref, stance, v2=()):
    return "\n".join([f"### {dec_id} — {date} — Test entry (thesis)", f"- Ticker(s): {tickers}", f"- Ref-price: {ref}",
                      f"- Stance: {stance}", "- Review-by: 2027-02-12", *v2, "- Outcome: open", ""])


def entry(*args, **kw):
    return ds._parse_lines(text(*args, **kw).splitlines())[0]


def closes(vals, days):
    return pd.Series(vals, index=pd.to_datetime(days), dtype=float)


ASML_CLOSES = {"ASML": closes([1764.0383, 1367.67], ["2026-07-08", "2026-12-30"]),
               "ASML.AS": closes([1525.1206, 1294.6], ["2026-07-08", "2026-12-30"])}


def test_decision_review_levels():
    e = entry("DEC-904", "2026-07-24", "AMD (NASDAQ, USD)", "$585.40 USD", "WAIT-FOR <=$520")
    got = [x["raw"] for x in dr.stance_levels(e, dr._entry_tickers(e))[0]]
    check("a venue note does not hide a WAIT-FOR level", got == ["AMD close <= 520 USD"], str(got))

    e = entry("DEC-905", "2026-07-08", "ASML", ASML_REF, "WAIT-FOR <=$1,620")
    got = [x["raw"] for x in dr.stance_levels(e, dr._entry_tickers(e))[0]]
    check("a dollar level on a dollar Ref-price is watched on NASDAQ's ASML, not Amsterdam's",
          got == ["ASML close <= 1620 USD"], str(got))

    e = entry("DEC-20261101-000004", "2026-11-01", TENCENT, TENCENT_REF, TENCENT_STANCE)
    lines, unread = dr.stance_levels(e, dr._entry_tickers(e))
    check("levels that follow the broker symbol are read on the line it stands for",
          [x["raw"] for x in lines] == ["0700.HK close <= 412 HKD", "0700.HK close <= 384 HKD", "0700.HK close <= 442 HKD"]
          and not unread, str((lines, unread)))
    fill = {"trade_time": "2026-11-05T02:00:00", "order_id": 1, "symbol": "NNND", "yahoo": None, "sec_type": "STK",
            "side": "BUY", "size": 1, "price": 1, "currency": "EUR"}
    got = dr.entry_fills(dr._entry_tickers(e), {"trades": [fill]}, "2026-11-01", "2026-12-31")
    check("a fill under the broker symbol still counts for the entry", [o["symbol"] for o in got] == ["NNND"], str(got))


def test_watched_tickers():
    tmp = tempfile.mkdtemp()
    try:
        for dec_id, tickers in (("DEC-20261101-000001", "OCDO.L (LSE, GBX/pence)"),
                                ("DEC-20261101-000002", "QCLD (peers QSFT, QCRM, QSEC, QDTA, QWFL, QOPS)"),
                                ("DEC-20261101-000003", "BOOK")):
            with open(os.path.join(tmp, dec_id + ".md"), "w", encoding="utf-8") as f:
                f.write(text(dec_id, "2026-11-01", tickers, "n/a", "HOLD"))
        asked = []
        dr.digest(tmp, "2026-12-31", closes_fn=lambda tk, start: None, events_fn=lambda tk, day: asked.append(tk))
        check("the earnings watch asks for each entry's own ticker, not its venue or peers",
              asked == ["OCDO.L", "QCLD"], str(asked))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_adherence():
    fills = [("2026-07-01", "BUY", "SPY", "SPY"), ("2026-07-20", "SELL", "ASML.AS", "ASML"),
             ("2026-11-05", "BUY", "0700.HK", "NNND"), ("2026-12-31", "BUY", "SPY", "SPY")]
    held = entry("DEC-905", "2026-07-08", "ASML", ASML_REF, "HOLD the line; no add")
    added = entry("DEC-20261101-000004", "2026-11-01", TENCENT, TENCENT_REF, TENCENT_STANCE)
    res = ad.build([held, added], fills)
    cls = {r["id"]: c for c, rows in res["entries"].items() for r in rows}
    check("a sale in the broker's ASML line contradicts a HOLD on ASML", cls.get("DEC-905") == "contradicted", str(cls))
    check("a line of one name and its broker symbol is one ticker, bought as called",
          cls.get("DEC-20261101-000004") == "followed", str((cls, res["excluded"])))

    # 1300 USD lies between the two listings: ASML last closed at 1367.67 USD, ASML.AS at 1294.6 EUR.
    wait = entry("DEC-20261101-000001", "2026-11-01", "ASML", "$1,800 USD", "WAIT-FOR",
                 v2=["- Trigger: ASML close <= 1300 USD -> BUY"])
    res = ad.build([wait], fills, closes_fn=lambda tk, start: ASML_CLOSES[tk])
    check("a dollar Trigger is tested on the dollar listing's closes", res["counts"]["consistent_inaction"] == 1,
          str(res["counts"]))


def test_fill_tags():
    got = [ft.entry_tickers(x) for x in (TENCENT, "NOVO-B.CO")]
    check("a name and its broker symbol are one ticker; a share class keeps its suffix",
          got == [["0700.HK"], ["NOVO-B.CO"]], str(got))

    with patch.dict(IBKR_YAHOO, {"QXFX": "QXFX.L"}):
        got = ft.entry_tickers("QXFX / QXFX.L; reference pair AUD/NZD; ISIN ZZ0000000008")
    check("fill tags use the currency product's listing once, without the reference pair or ISIN",
          got == ["QXFX.L"], str(got))


def test_prior_context():
    tmp = tempfile.mkdtemp()
    try:
        ddir, theses, log = (os.path.join(tmp, x) for x in ("decisions", "theses", "LOG.md"))
        os.makedirs(ddir)
        os.makedirs(theses)
        with open(log, "w", encoding="utf-8") as f:
            f.write(text("DEC-906", "2026-08-13", PEERED, "XMPL.T ¥61,250 (2026-08-13)", "WAIT-FOR / PASS at ¥61,250")
                    + "\n" + text("DEC-905", "2026-07-08", "ASML", ASML_REF, "HOLD the line; no add"))
        ask = lambda tk, **kw: pc.prior_context(tk, asof="2026-12-30", ddir=ddir, log=log, theses=theses, **kw)  # noqa: E731
        with served_by_yahoo(ASML_CLOSES):
            asml = ask("ASML")["decisions"]
        got = [[d["id"] for d in asml], [d["id"] for d in ask("XMPL.T", prices=False)["decisions"]]]
        check("a decision is a prior one on the name it was about, not on the peers its line lists",
              got == [["DEC-905"], ["DEC-906"]], str(got))
        # 1367.67 / 1800 - 1 = -24.02%; Amsterdam's euro close would be a currency mismatch.
        check("the move since a dollar Ref-price is NASDAQ's", asml and asml[-1]["move_since_pct"] == -24.02, str(asml[-1:]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_decision_review_levels()
    test_watched_tickers()
    test_adherence()
    test_fill_tags()
    test_prior_context()
    print(f"\n{len(FAILURES)} failure(s): {FAILURES}" if FAILURES else "\nall ticker reader tests passed")
    sys.exit(1 if FAILURES else 0)
