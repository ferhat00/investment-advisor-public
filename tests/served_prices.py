"""The one stand-in for Yahoo with prices a test names: common's fetches run for real on top of it, so every tool gets
both series, dividend-adjusted and as traded, however it imports them. (test_price_fallback.py answers with Yahoo's
saved files instead.)"""
import contextlib
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import common  # noqa: E402


def quoted(prices, units):
    prices = prices.copy()
    prices.attrs["quote_units"] = units
    return prices


@contextlib.contextmanager
def served_by_yahoo(closes, units=None):
    """Yahoo answers common.yf_history and common.traded_history with `closes`: symbol -> daily closes as Yahoo
    serves them (FX rows included), or a frame when a test needs splits beside them; one series for both fetches, as
    for a line that pays no dividend. No cache, network or broker leg; a symbol not in `closes` has no data."""
    def frame(tk, *_):
        got = closes.get(tk)
        if got is None:
            return None
        frame = got if isinstance(got, pd.DataFrame) else got.rename("Close").to_frame()
        unit = (units or {}).get(tk)
        return quoted(frame, unit) if unit else frame

    none = lambda *a, **k: None  # noqa: E731
    swap = {"_yf_leg": frame,
            "_yahoo_chart_fallback": none, "_ibkr_staged": none, "_openbb_leg": none, "_record_needed": none,
            "_retry": lambda fetch, **k: fetch(), "_cached": lambda kind, key, fetch, ttl=None: fetch()}
    saved = {k: getattr(common, k) for k in swap}
    for k, v in swap.items():
        setattr(common, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(common, k, v)
