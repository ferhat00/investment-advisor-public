"""Offline tests for the return matrix behind tools/portfolio_opt.py and the book mode of tools/report_builder.py.

Intent: a day without a price is never a day of no change. Both tools used to carry the last price forward.
Run: python tests/test_portfolio_opt.py
"""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
from unittest import mock

import numpy as np
import pandas as pd
import plotly.graph_objects as go

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import portfolio_opt as po  # noqa: E402
import report_builder as rb  # noqa: E402

FAILURES = []
DAYS = pd.bdate_range("2026-03-02", periods=80)
SHUT = DAYS[40]


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def near(a, b, tol):
    return a is not None and abs(a - b) <= tol


def prices():
    """One company on two exchanges, NYC and TYO, at the same price: 80 weekdays, +4% on day 10, -10% on day 40
    and -5% on day 41, else flat. TYO is shut on day 40, so it has no price that day."""
    r = np.zeros(80)
    r[10], r[40], r[41] = 0.04, -0.10, -0.05
    nyc = pd.Series(100 * np.cumprod(1 + r), index=DAYS)
    return {"NYC": nyc, "TYO": nyc.drop(SHUT)}


@contextlib.contextmanager
def book(px):
    """A book file holding each name of `px` at the same value, with `px` served in place of Yahoo."""
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(po, "_resolve", lambda r, period, gaps: (r["ticker"], px[r["ticker"]], 1.0)), \
            mock.patch.object(po, "to_base_prices", lambda s, *_, **__: s):
        path = os.path.join(tmp, "portfolio_context.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"base_ccy": "GBP", "rows": [{"ticker": t, "ccy": "GBP", "gbp": 1000.0} for t in px]}, fh)
        yield path


def optimize(px):
    with book(px) as path:
        return po.optimize("hrp", argparse.Namespace(book=path, period="1y", rf=0.045))


def test_optimizer():
    """Two lines in one company carry the same risk, so each is half of the book's: 50% and 50%. Carrying TYO's
    price over day 40 gives it 57.9%; its own returns without day 40 give it 71%.
    The 79 prices both have give 78 returns over 79 trading days: +4%, 0.90 x 0.95 - 1 = -14.5%, and 76 zeros.
    Return: 252 / 79 x (0.04 - 0.145) = -33.49%.
    Volatility: mean square (0.0016 + 0.021025) / 78 = 0.00029006, less the squared mean (0.105 / 78)^2 =
    0.00000181, is 0.00028825 a row; 252 x 78 / 79 = 248.81 rows a year; sqrt(0.071720) = 26.78%."""
    out = optimize(prices())
    cur = out["current"]
    check("a shut exchange: two lines in one company carry equal risk",
          near(cur["risk_contrib_pct"]["TYO"], 50.0, 0.01) and near(cur["risk_contrib_pct"]["NYC"], 50.0, 0.01),
          str(cur["risk_contrib_pct"]))
    check("a shut exchange: the year's volatility and return by hand",
          near(cur["vol_ann_pct"], 26.78, 0.01) and near(cur["exp_ret_ann_pct"], -33.49, 0.01),
          f"{cur['vol_ann_pct']} {cur['exp_ret_ann_pct']}")
    check("the output counts the days used and names the holding that lacks one", out["obs_days"] == 78
          and [g for g in out["gaps"] if g.startswith("79 of 80 price days used") and g.endswith("price: TYO 1")],
          str(out["gaps"]))


def test_recent_listing():
    """NEW has the last 62 prices, so it enters on its own count (61 returns), but TYO is shut on three of those
    days: 59 prices in common, 58 returns, under the 60 the matrix needs. The book keeps the other two names."""
    px = prices()
    px["TYO"] = px["TYO"].drop(DAYS[[50, 60]])
    px["NEW"] = px["NYC"].iloc[-62:]
    out = optimize(px)
    check("a listing too recent for the days in common leaves the other names in", out["n_in_matrix"] == 2
          and set(out["current"]["weights_pct"]) == {"NYC", "TYO"} and any(g.startswith("NEW: 62 prices") for g in out["gaps"]),
          str(out["gaps"]))


def test_book_pack():
    """The chart's book and benchmark lines start together and end on the company's own move, 1.04 x 0.90 x 0.95 - 1 =
    -11.08%. SPY stands in with the same prices and every trading day; on the book's days alone its day 40 would be
    lost and it would end at -1.20%."""
    px, figs = prices(), []
    with book(px) as path, mock.patch.object(rb, "yf_history", lambda *_, **__: pd.DataFrame({"Close": px["NYC"]})), \
            mock.patch.object(go.Figure, "write_html", lambda fig, *_, **__: figs.append(fig)), \
            contextlib.redirect_stdout(io.StringIO()) as printed:
        rb.book_pack(path, os.path.join(os.path.dirname(path), "charts"))
    line = {t.name: t for t in figs[0].data}
    ends = {n: (line[n].y[0], line[n].y[-1]) for n in ("Book", "SPY")}
    check("chart: the book and the benchmark keep the move of the day left out",
          all(near(a, 0.0, 1e-9) and near(z, -11.08, 0.001) for a, z in ends.values()), str(ends))
    check("chart: equal risk bars for two lines in one company",
          all(near(v, 50.0, 0.01) for v in line["Risk contrib %"].y), str(list(line["Risk contrib %"].y)))
    check("chart: the printed result names the holding that lacks a day", "price: TYO 1" in printed.getvalue(),
          printed.getvalue().strip())


if __name__ == "__main__":
    test_optimizer()
    test_recent_listing()
    test_book_pack()
    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall ok")
    sys.exit(1 if FAILURES else 0)
