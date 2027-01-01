"""Technical analysis. CLI: python technicals.py NVDA [period]"""
import sys
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from common import yf_history, jprint, rnd, main_guard
from regime import hurst, hurst_null, variance_ratio, regime_label

def rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / dn)

def macd(close, fast=12, slow=26, sig=9):
    m = close.ewm(span=fast, min_periods=fast).mean() - close.ewm(span=slow, min_periods=slow).mean()
    s = m.ewm(span=sig, min_periods=sig).mean()
    return m, s, m - s

def atr(df, n=14):
    tr = pd.concat([df.High - df.Low, (df.High - df.Close.shift()).abs(),
                    (df.Low - df.Close.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()

def adx(df, n=14):
    up, dn = df.High.diff(), -df.Low.diff()
    plus = np.where((up > dn) & (up > 0), up, 0.0)
    minus = np.where((dn > up) & (dn > 0), dn, 0.0)
    trur = atr(df, n)
    pdi = 100 * pd.Series(plus, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / trur
    mdi = 100 * pd.Series(minus, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / trur
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi)
    return dx.ewm(alpha=1 / n, adjust=False).mean(), pdi, mdi

def _pivots(v, w=5):
    """Positional indices of local highs/lows (w bars on each side)."""
    highs, lows = [], []
    for i in range(w, len(v) - w):
        seg = v[i - w:i + w + 1]
        if np.argmax(seg) == w: highs.append(i)
        if np.argmin(seg) == w: lows.append(i)
    return highs, lows

def divergence(price, osc, w=5, lookback=120):
    """Automated price/oscillator divergence on the last two swing pivots.
    bearish = price higher-high while osc lower-high; bullish = mirror."""
    p = price.tail(lookback).to_numpy(); o = osc.tail(lookback).to_numpy()
    ph, pl = _pivots(p, w)
    res = "none"
    if len(ph) >= 2 and p[ph[-1]] > p[ph[-2]] and o[ph[-1]] < o[ph[-2]]:
        res = "bearish"
    if len(pl) >= 2 and p[pl[-1]] < p[pl[-2]] and o[pl[-1]] > o[pl[-2]]:
        if res == "none" or pl[-1] > ph[-1]:
            res = "bullish"
    return res

# Latest UTC time at which a venue's regular session is surely over (conservative: the later of
# the winter/summer close, plus a margin for the closing auction). Unlisted suffix -> the US close.
_CLOSE_UTC = {"": (21, 0), "TO": (21, 0), "V": (21, 0), "L": (16, 45), "DE": (17, 45), "F": (17, 45),
              "PA": (17, 45), "AS": (17, 45), "MI": (17, 45), "MC": (17, 45), "BR": (17, 45),
              "SW": (17, 45), "ST": (17, 45), "OL": (16, 30), "CO": (17, 0), "HE": (17, 45),
              "T": (6, 45), "HK": (8, 15), "AX": (6, 15), "SI": (9, 15), "KS": (6, 45), "TW": (5, 45),
              "NS": (10, 15), "BO": (10, 15)}


def partial_session(last_bar_date, ticker=None, now=None):
    """True when the last daily bar is today's and that venue's session may still be open, so
    its close, high/low and volume are still forming. FX/futures trade near-continuously:
    their today bar is always partial."""
    now = now or datetime.now(timezone.utc)
    if last_bar_date != now.date():
        return False
    t = str(ticker or "").upper()
    if t.endswith("=X") or t.endswith("=F"):
        return True
    suffix = t.rsplit(".", 1)[1] if "." in t else ""
    hh, mm = _CLOSE_UTC.get(suffix, _CLOSE_UTC[""])
    return (now.hour, now.minute) < (hh, mm)


def _ret_pct(c, k):
    """k-trading-day return in %, last close vs the close k sessions earlier (None if too short)."""
    return rnd(100 * (c.iloc[-1] / c.iloc[-1 - k] - 1)) if len(c) > k else None


def _rounded(value, nd=2):
    return None if value is None or pd.isna(value) else rnd(value, nd)


def analyze(df, ticker=None, now=None):
    c = df.Close
    n = len(c)
    partial = partial_session(c.index[-1].date(), ticker, now)
    e20 = c.ewm(span=20, min_periods=20).mean()
    e50 = c.ewm(span=50, min_periods=50).mean()
    e200 = c.ewm(span=200, min_periods=200).mean()
    r = rsi(c); m, ms, mh = macd(c); a = atr(df); ax, pdi, mdi = adx(df)
    bb_mid = c.rolling(20).mean(); bb_sd = c.rolling(20).std(ddof=0)   # Bollinger: population sd
    last = c.iloc[-1]
    vol20 = df.Volume.rolling(20).mean()
    # a still-forming bar has a fraction of a day's volume: compare the last COMPLETE bar instead
    vol_i = -2 if partial and len(df) > 21 else -1
    sma50 = c.rolling(50).mean().iloc[-1] if len(c) >= 50 else np.nan
    sma200 = c.rolling(200).mean().iloc[-1] if len(c) >= 200 else np.nan
    out = {
        "last": rnd(last),
        "history_rows": n,
        "asof_date": str(c.index[-1].date()),
        "asof_confirmed_session": not partial,
        "asof_partial_session": partial,
        "ema20": _rounded(e20.iloc[-1]), "ema50": _rounded(e50.iloc[-1]), "ema200": _rounded(e200.iloc[-1]),
        "above_ema200": None if pd.isna(e200.iloc[-1]) else bool(last > e200.iloc[-1]),
        "ema50_vs_200": None if pd.isna(e50.iloc[-1]) or pd.isna(e200.iloc[-1]) else ("golden" if e50.iloc[-1] > e200.iloc[-1] else "death"),
        # the conventional golden/death STATE is on simple MAs (null under 200 bars)
        "sma50_vs_200_state": (None if np.isnan(sma200) else
                               "golden" if sma50 > sma200 else "death"),
        "rsi14": _rounded(r.iloc[-1]),
        "macd_hist": _rounded(mh.iloc[-1], 3), "macd_cross": None if pd.isna(mh.iloc[-1]) else ("bull" if m.iloc[-1] > ms.iloc[-1] else "bear"),
        "atr14": _rounded(a.iloc[-1]), "atr_pct": _rounded(100 * a.iloc[-1] / last),
        "adx14": None if n < 28 else _rounded(ax.iloc[-1]), "di_bias": None if n < 28 or pd.isna(pdi.iloc[-1]) or pd.isna(mdi.iloc[-1]) else ("bull" if pdi.iloc[-1] > mdi.iloc[-1] else "bear"),
        # bb_sigma = true stdev distance from the 20d mean; bb_band_units = the same
        # distance in half-band widths (band edge = +-1.0, since a std BB is mid +-2sd)
        # -- exactly 2x smaller. A run once misread bb_band_units as raw sigma and
        # understated a stretch by 2x, so both are emitted rather than one ambiguous field.
        "bb_sigma": _rounded((last - bb_mid.iloc[-1]) / bb_sd.iloc[-1], 2),
        "bb_band_units": _rounded((last - bb_mid.iloc[-1]) / (2 * bb_sd.iloc[-1]), 2),
        "pct_off_52w_high": _rounded(100 * (last / c.tail(252).max() - 1)) if n >= 252 else None,
        "pct_above_52w_low": _rounded(100 * (last / c.tail(252).min() - 1)) if n >= 252 else None,
        "pct_off_available_high": _rounded(100 * (last / c.max() - 1)),
        "pct_above_available_low": _rounded(100 * (last / c.min() - 1)),
        # k-session returns: last close vs the close k sessions back (21/63/126/252)
        "ret_1m_pct": _ret_pct(c, 21),
        "ret_3m_pct": _ret_pct(c, 63),
        "ret_6m_pct": _ret_pct(c, 126),
        "ret_12m_pct": _ret_pct(c, 252),
        "vol_vs_20d_avg": _rounded(df.Volume.iloc[vol_i] / vol20.iloc[vol_i], 2),
        "dist_to_ema50_atr": _rounded((last - e50.iloc[-1]) / a.iloc[-1], 1),
        "support_zone": None if pd.isna(e50.iloc[-1]) or pd.isna(bb_mid.iloc[-1]) or pd.isna(bb_sd.iloc[-1]) else rnd(min(e50.iloc[-1], bb_mid.iloc[-1] - 2 * bb_sd.iloc[-1])),
        "resistance_52w_high": rnd(c.tail(252).max()) if n >= 252 else None,
        "resistance_available_high": rnd(c.max()),
    }

    # --- regime gate (Hurst + Lo-MacKinlay variance ratio) -----------------
    lr = np.log(c / c.shift()).dropna()
    h = hurst(c); vr20, z20 = variance_ratio(lr, 20)
    label, conf = regime_label(h, vr20, z20, n=len(c))
    h_mu, h_sd = hurst_null(len(c))
    out["hurst"] = rnd(h, 3)
    out["hurst_null_mean"] = rnd(h_mu, 3)
    out["hurst_null_sd"] = rnd(h_sd, 3)
    out["variance_ratio_20"] = rnd(vr20, 2)
    out["variance_ratio_20_z"] = rnd(z20, 2)
    out["regime"] = "insufficient_history" if n < 63 else label
    out["regime_confidence"] = "low" if n < 63 else conf

    # --- systematic trend signals that survive testing ---------------------
    # Trend factor: signed agreement across MA lookbacks (Han-Zhou-Zhu 2016), -1..+1
    lbs = [l for l in (5, 10, 20, 50, 100, 200) if len(c) > l]
    frac_above = np.mean([bool(last > c.rolling(l).mean().iloc[-1]) for l in lbs])
    out["trend_factor"] = rnd(2 * frac_above - 1, 2)
    # Time-series momentum, 12m skip-most-recent-month (Moskowitz-Ooi-Pedersen 2012)
    if len(c) > 252:
        tsmom = 100 * (c.iloc[-22] / c.iloc[-253] - 1)   # t-252 -> t-21: skip the latest month
        out["tsmom_12_1_pct"] = rnd(tsmom)
        out["tsmom_signal"] = "long" if tsmom > 0 else "short"
    else:
        out["tsmom_12_1_pct"] = None; out["tsmom_signal"] = "n/a"
    # Moving-average distance, 21d vs 200d (Avramov-Kaplanski-Subrahmanyam 2021)
    if len(c) > 200:
        mad = c.rolling(21).mean().iloc[-1] / c.rolling(200).mean().iloc[-1]
        out["mad_ratio"] = rnd(mad, 3)
        out["mad_pct"] = rnd(100 * (mad - 1))
    else:
        out["mad_ratio"] = None; out["mad_pct"] = None
    # 52-week-high proximity as an anchoring/continuation signal (George-Hwang 2004)
    if n >= 252:
        prox = last / c.tail(252).max()
        out["high52_proximity"] = rnd(prox, 3)
        out["high52_read"] = ("at/near high — anchoring continuation zone" if prox >= 0.95
                              else "mid-range" if prox >= 0.80 else "far below high")
    else:
        out["high52_proximity"] = None
        out["high52_read"] = "insufficient history for a 52-week read"
    out["available_high_proximity"] = rnd(last / c.max(), 3)
    # Automated momentum divergences (objective, not eyeballed)
    out["divergence_rsi"] = divergence(c, r)
    out["divergence_macd"] = divergence(c, mh)

    if n < 200:
        out["trend_score_0_5"] = None
        out["read"] = "insufficient history for a 200-day trend score"
        return out
    score = sum([out["above_ema200"], out["ema50_vs_200"] == "golden",
                 out["macd_cross"] == "bull", out["di_bias"] == "bull",
                 45 <= (out["rsi14"] or 0) <= 70])
    out["trend_score_0_5"] = score
    out["read"] = ("strong uptrend" if score >= 4 else "uptrend" if score == 3
                   else "mixed" if score == 2 else "downtrend")
    return out

def main():
    ticker = sys.argv[1]
    period = sys.argv[2] if len(sys.argv) > 2 else "2y"
    jprint(analyze(yf_history(ticker, period=period), ticker=ticker))

if __name__ == "__main__":
    main_guard(main)
