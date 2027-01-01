"""Shared helpers for the investment-committee tool library."""
import hashlib
import io
import json
import math
import os
import pickle
import sys
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse
import numpy as np
import pandas as pd


def _ensure_ca_bundle(verify_paths=None):
    """Point urllib at certifi's CA bundle when the interpreter has none of its own.

    python.org macOS builds ship without a usable OpenSSL CA file until "Install
    Certificates.command" is run, so every urllib HTTPS fetch (FRED, EDGAR, fetch_csv,
    the Yahoo chart fallback and the yahoo_urllib .info shim) fails CERTIFICATE_VERIFY_FAILED
    and the tools silently degrade to n/a. yfinance's own curl_cffi transport is unaffected,
    which hid it. Only acts when SSL_CERT_FILE is unset AND the default cafile/capath do not
    exist, so Linux CI and proxy sessions that rely on the system CA store are untouched.
    Returns the path it set, or None."""
    if os.environ.get("SSL_CERT_FILE"):
        return None
    try:
        import ssl
        vp = verify_paths or ssl.get_default_verify_paths()
        if (vp.cafile and os.path.isfile(vp.cafile)) or (vp.capath and os.path.isdir(vp.capath)
                                                        and os.listdir(vp.capath)):
            return None
        import certifi
        path = certifi.where()
    except Exception:
        return None
    if path and os.path.isfile(path):
        os.environ["SSL_CERT_FILE"] = path
        return path
    return None


_ensure_ca_bundle()

def _ser(o):
    if isinstance(o, np.integer): return int(o)
    if isinstance(o, np.floating): return None if np.isnan(o) else float(o)
    if isinstance(o, pd.Timestamp): return o.strftime("%Y-%m-%d")
    if isinstance(o, np.ndarray): return o.tolist()
    return str(o)

def jprint(obj):
    print(json.dumps(obj, indent=2, default=_ser))

def rnd(x, nd=2):
    try:
        if x is None or (isinstance(x, float) and np.isnan(x)): return None
        return round(float(x), nd)
    except (TypeError, ValueError):
        return None

def pct100(x, nd=2):
    """Fraction -> percent that keeps a missing value missing: None (not 0.0) when x is None or
    not numeric. `rnd((x or 0) * 100)` reported 0% short interest for every name Yahoo lacks."""
    try:
        return None if x is None else rnd(float(x) * 100, nd)
    except (TypeError, ValueError):
        return None

# --- Runtime hardening: main-guard, retry, network cache -------------------
# A committee run spawns many tools as parallel processes that hit the same
# yfinance/FRED endpoints. The cache is user-level (shared across tools AND
# runs, atomic writes so concurrent tools can't corrupt it); retry absorbs
# transient 429s; main_guard turns any crash into one machine-readable JSON
# line so the orchestrator's shell never has to parse a traceback.

_CACHE_TTL = 4 * 3600  # seconds; intraday staleness is analytically fine here


_NEG_ARG = None


def normalize_negative_args(argv):
    """Rewrite `--opt -5e9` / `--opt -1.5` / `--opt -0.05,0.1` into `--opt=-5e9` etc.

    argparse only treats `-123` and `-1.5` as negative numbers; `-5e9` or `-5.2e10` (and a
    comma list starting with a negative) are read as unknown options, so `--net-debt -5.2e10`
    fails. Only a numeric-looking token that directly follows a bare `--opt` is rewritten.
    Returns a new list; the input is not modified."""
    import re
    global _NEG_ARG
    if _NEG_ARG is None:
        _NEG_ARG = re.compile(r"^-(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?:,-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)*$")
    out = []
    for tok in argv:
        if out and out[-1].startswith("--") and "=" not in out[-1] and _NEG_ARG.match(tok):
            out[-1] = f"{out[-1]}={tok}"
        else:
            out.append(tok)
    return out


def main_guard(fn):
    """Run a tool's entry point; uncaught exceptions become a single JSON error
    on stdout + exit 1. The entry point must do its own sys.argv unpacking so
    missing-arg IndexErrors are caught too.
    Usage:  if __name__ == "__main__": main_guard(main)"""
    try:
        fn()
    except SystemExit:
        raise
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}",
                          "tool": os.path.basename(sys.argv[0]),
                          "argv": sys.argv[1:]}))
        sys.exit(1)


def parse_list(s):
    """Comma-separated CLI argument -> clean list (the shared peer-list idiom)."""
    return [x.strip() for x in str(s or "").split(",") if x.strip()]


def _cache_dir():
    root = os.environ.get("IC_CACHE_DIR") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
        or tempfile.gettempdir(), "investment-advisor-cache")
    os.makedirs(root, exist_ok=True)
    return root


def _cached(kind, key, fetch, ttl=None):
    """File-based TTL cache. IC_CACHE_TTL=0 disables; corrupt/stale entries fall
    through to a live fetch; failures are never cached."""
    ttl = _CACHE_TTL if ttl is None else ttl
    env = os.environ.get("IC_CACHE_TTL")
    if env is not None:
        try:
            ttl = float(env)
        except ValueError:
            pass
    if ttl <= 0:
        return fetch()
    path = os.path.join(_cache_dir(),
                        f"{kind}-{hashlib.sha1(str(key).encode()).hexdigest()[:24]}.pkl")
    try:
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
            with open(path, "rb") as f:
                return pickle.load(f)
    except Exception:
        pass
    val = fetch()
    try:
        fd, tmp = tempfile.mkstemp(dir=_cache_dir())
        with os.fdopen(fd, "wb") as f:
            pickle.dump(val, f)
        os.replace(tmp, path)  # atomic — parallel tools can't see a torn write
    except Exception:
        pass
    return val


def _retry(fetch, attempts=3, base_delay=1.5, no_retry=()):
    """Retry transient network failures with exponential backoff. Exceptions in
    `no_retry` (deterministic outcomes like empty-ticker ValueError) re-raise at once."""
    for i in range(attempts):
        try:
            return fetch()
        except no_retry:
            raise
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(base_delay * (2 ** i))


def fred(series_id, start="2000-01-01"):
    """Keyless FRED fetch via fredgraph CSV endpoint. Returns a pandas Series.
    Cached (full series, sliced by `start` after) + retried."""
    def _fetch():
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
        s = pd.read_csv(url, index_col=0, parse_dates=True).iloc[:, 0]
        return pd.to_numeric(s, errors="coerce").dropna()
    s = _cached("fred", series_id, lambda: _retry(_fetch))
    return s[s.index >= start]

_RF_FALLBACK = 0.04
_RF_SERIES = {"3m": "DGS3MO", "10y": "DGS10"}


def risk_free(tenor="3m"):
    """Risk-free rate as a decimal -> (value, source). Resolved lazily at call time.
    RF_OVERRIDE env wins (source "override"); else latest FRED DGS3MO ("3m") / DGS10
    ("10y") /100 (source "FRED:<series>"); on ANY failure (bad override, no network,
    empty series, unknown tenor) -> (0.04, "fallback:0.04"). Never raises."""
    try:
        ov = os.environ.get("RF_OVERRIDE")
        if ov is not None and ov.strip() != "":
            v = float(ov)
            if math.isfinite(v):
                return v, "override"
        series = _RF_SERIES[str(tenor).lower()]
        v = float(fred(series).iloc[-1]) / 100.0
        if math.isfinite(v):
            return v, f"FRED:{series}"
    except Exception:
        pass
    return _RF_FALLBACK, f"fallback:{_RF_FALLBACK}"

# --- London dividend adjustment ---------------------------------------------
# Yahoo's adjusted close for pence-quoted London lines (currency "GBp") applies each dividend at
# 1/100 of its size: the dividend series is in pence like the price, but the factor is built as if
# it were in pounds, so the "adjusted" series is effectively price-only. Measured over 5y on
# 2026-12-11: RIO.L adj/close 0.9966 where its own dividends imply 0.7084 (the RIO ADR, adjusted
# correctly, shows 0.7073); BP.L 0.9975 vs 0.7802; SHEL.L 0.9981 vs 0.8251. London lines quoted in
# GBP or USD (VUSA.L, IGLT.L, IDTL.L) are adjusted correctly and match the rebuild below. So both
# Yahoo legs fetch UNADJUSTED daily bars for .L symbols and rebuild the factor here from the
# dividend series in the price's own unit, which is right whatever the line's quote currency.
# Every other venue keeps Yahoo's own factor unchanged.


def dividend_adjust_ohlc(df, dividends):
    """Back-adjust unadjusted OHLC for cash dividends, as yfinance auto_adjust does: every bar
    before an ex-date is scaled by (1 - D / Close on the last bar before the ex-date). `dividends`
    is a Series indexed by ex-date in the SAME unit as the prices (None or empty: no change). An
    event with no earlier bar, or a factor outside (0, 1), is skipped. Volume and every other
    column are left as they are. Pure."""
    out = df.copy()
    if dividends is None or len(dividends) == 0 or out.empty:
        return out
    divs = pd.to_numeric(pd.Series(dividends), errors="coerce")
    close = out["Close"]
    factor = pd.Series(1.0, index=out.index)
    for ex, amt in divs[divs > 0].sort_index().items():
        prior = close[close.index < ex].dropna()
        if prior.empty:
            continue
        f = 1.0 - float(amt) / float(prior.iloc[-1])
        if 0 < f < 1:
            factor[factor.index < ex] *= f
    for c in ("Open", "High", "Low", "Close"):
        if c in out.columns:
            out[c] = out[c] * factor
    return out


def repair_pence_flips(df):
    """Rescale bars Yahoo sent in pounds inside a pence series (seen on FTV.L from 2025-09: the
    history alternates between 61 and 0.61, so every return and volatility figure is nonsense).
    Acts only when the close jumps by more than 50x in BOTH directions, which no real price path
    does; bars under 1/50th of the highest close are then multiplied by 100. Dividends stay as
    Yahoo sent them (pence). Pure."""
    if df is None or df.empty or "Close" not in df.columns:
        return df
    close = df["Close"].dropna()
    step = close / close.shift(1)
    if not ((step > 50).any() and (step < 1 / 50).any()):
        return df
    low = df["Close"] < close.max() / 50
    out = df.copy()
    for c in ("Open", "High", "Low", "Close"):
        if c in out.columns:
            out.loc[low, c] = out.loc[low, c] * 100
    return out


# Share consolidations Yahoo never back-adjusted: symbol -> [(first post-consolidation session,
# old shares per new share)]. Add one only with the issuer's release as evidence.
UNADJUSTED_CONSOLIDATIONS = {
    "TLO.TO": [("2026-01-27", 10.0)],  # 1-for-10, completed 2026-01-23 (issuer release)
}


def repair_consolidations(df, ticker):
    """Restate bars before a registered consolidation on the post-consolidation share basis
    (prices x ratio, volume / ratio). Acts only while the frame still shows the jump (first
    post-event close more than half the ratio above the close before it), so a later vendor fix
    is never applied twice. Pure."""
    events = UNADJUSTED_CONSOLIDATIONS.get(str(ticker).upper())
    if not events or df is None or df.empty or "Close" not in df.columns:
        return df
    out = df
    for when, ratio in events:
        before = out.index < pd.Timestamp(when)
        pre, post = out.loc[before, "Close"].dropna(), out.loc[~before, "Close"].dropna()
        if pre.empty or post.empty or post.iloc[0] / pre.iloc[-1] < ratio / 2:
            continue
        out = out.copy()
        for c in ("Open", "High", "Low", "Close"):
            if c in out.columns:
                out.loc[before, c] = out.loc[before, c] * ratio
        if "Volume" in out.columns:
            out["Volume"] = out["Volume"].astype(float)
            out.loc[before, "Volume"] = out.loc[before, "Volume"] / ratio
    out.attrs.update(df.attrs)
    return out


def _london_daily(ticker, interval):
    """True for the bars whose dividend factor we rebuild: daily bars of a .L symbol."""
    return interval == "1d" and venue_suffix(ticker) == "L"


def _chart_events(res, tz, kind):
    """Dividend or split events of a v8 chart result -> Series by session date (tz-naive): a dividend's
    amount in Yahoo's units, a split's new shares per old share (numerator / denominator, as yfinance's
    Stock Splits)."""
    ev = list(((res.get("events") or {}).get(kind) or {}).values())
    if not ev:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    when = pd.to_datetime([e.get("date") for e in ev], unit="s", utc=True)
    when = (when.tz_convert(tz) if tz else when).normalize().tz_localize(None)
    if kind == "splits":
        num, den = (pd.to_numeric(pd.Series([e.get(k) for e in ev]), errors="coerce")
                    for k in ("numerator", "denominator"))
        vals = (num / den).where(den > 0).to_numpy()
    else:
        vals = [e.get("amount") for e in ev]
    return pd.Series(vals, index=when, dtype=float).dropna().sort_index()


def _with_actions(df, divs, splits, tz, interval):
    """df plus yfinance's Dividends and Stock Splits columns, 0.0 on bars with no event, placed as yfinance
    merges them: a daily bar carries its session date's events, and an event on a date with no bar gets a row
    of its own with no prices (Yahoo can list an ex-date before that session's bar exists); a weekly or monthly
    bar carries the events from its start to the next bar's; on intraday bars an event sits on its date's first
    bar, and one on a date with no bars is dropped."""
    daily = interval.endswith(("d", "wk", "mo"))
    out = df
    if interval == "1d":
        out = df.reindex(df.index.union(divs.index).union(splits.index))
    if daily:
        keys, side = out.index, "right"
    else:
        utc = pd.DatetimeIndex(out.index).tz_localize("UTC")
        keys, side = (utc.tz_convert(tz) if tz else utc).normalize().tz_localize(None), "left"
    n = len(out)
    out = out.copy()
    for col, ev, how in (("Dividends", divs, "sum"), ("Stock Splits", splits, "prod")):
        vals = np.zeros(n)
        if n and len(ev):
            pos = keys.searchsorted(ev.index, side=side) - (1 if daily else 0)
            ok = (pos >= 0) & (pos < n)
            if not daily:
                ok &= np.asarray(keys[np.clip(pos, 0, n - 1)] == ev.index)
            on_bar = pd.Series(ev.to_numpy()[ok]).groupby(pos[ok]).agg(how)
            vals[on_bar.index.to_numpy()] = on_bar.to_numpy()
        out[col] = vals
    return out


def _period_offset(period):
    """A yfinance `period` such as 5d, 1wk, 1mo or 2y as a DateOffset; None for max, ytd or none."""
    import re
    m = re.fullmatch(r"(\d+)(d|wk|mo|y)", str(period or "").lower())
    if not m:
        return None
    unit = {"d": "days", "wk": "weeks", "mo": "months", "y": "years"}[m.group(2)]
    return pd.DateOffset(**{unit: int(m.group(1))})


def _history_window(period, start, end):
    """(start, end) of a .history() call as yfinance reads them, for the chart fallback; (None, None)
    when the call names neither, so `period` alone sets the range. A period beside one bound is the
    window's length; end alone reaches back one month, yfinance's default."""
    lo, hi = (pd.Timestamp(x) if x else None for x in (start, end))
    if lo is None and hi is None:
        return None, None
    step = _period_offset(period or ("1mo" if lo is None else None))
    if lo is None:
        lo = hi - step if step is not None else None
    elif hi is None and step is not None:
        hi = lo + step
    return lo, hi


def _bound_on_index(when, tz, daily):
    """A start or end on the chart frame's clock: session dates for daily+ bars, tz-naive UTC for
    intraday ones. A tz-naive bound is in the exchange's time zone, as yfinance reads it."""
    ts = pd.Timestamp(when)
    if daily:
        return ts.tz_convert(tz).tz_localize(None) if ts.tz is not None and tz else ts.tz_localize(None)
    if ts.tz is None:
        ts = ts.tz_localize(tz) if tz else ts.tz_localize("UTC")
    return ts.tz_convert("UTC").tz_localize(None)


def _yahoo_chart_fallback(ticker, period, interval, start=None, end=None, auto_adjust=True, actions=True):
    """Keyless Yahoo v8 chart JSON via urllib, shaped like yfinance's
    .history(auto_adjust=auto_adjust, actions=actions). Used when yfinance's default transport is
    unavailable (e.g. curl_cffi's TLS gets reset behind an egress proxy while
    plain urllib — which honours the system CA + HTTPS_PROXY — still works).
    Same graceful-degradation seam as fetch_csv/fred above.

    auto_adjust=False keeps Yahoo's closes (split-adjusted, not dividend-adjusted) and adds Adj Close;
    actions=True adds Dividends and Stock Splits (see _with_actions). The defaults match yfinance's
    adjusted frame with corporate actions; the .history shim passes the caller's own values.

    Given a start or end (see _history_window), it serves the bars from start up to but not
    including end, as yfinance does, and `period` is not read."""
    if start is None and end is None:
        span = f"range={period}"
    else:
        # A day wider on each side: the exchange's time zone is known only from the answer, and a
        # session can open up to 14 hours either side of UTC midnight. The frame is trimmed below.
        p1 = 0 if start is None else int(pd.Timestamp(start).timestamp()) - 86400
        p2 = int(time.time()) if end is None else int(pd.Timestamp(end).timestamp()) + 86400
        span = f"period1={max(p1, 0)}&period2={p2}"
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(str(ticker))}"
           f"?{span}&interval={interval}&events=div,splits")
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read())
    res = (data.get("chart", {}).get("result") or [None])[0]
    if not res or "timestamp" not in res:
        raise ValueError(f"No price data for {ticker}")
    ind = res.get("indicators", {})
    q = (ind.get("quote") or [{}])[0]
    idx = pd.to_datetime(res["timestamp"], unit="s", utc=True)
    meta = res.get("meta") or {}
    tz = meta.get("exchangeTimezoneName")
    daily = interval.endswith(("d", "wk", "mo"))
    if daily:  # normalize to session date
        idx = (idx.tz_convert(tz) if tz else idx).normalize().tz_localize(None)
    else:
        idx = idx.tz_localize(None)
    df = pd.DataFrame({"Open": q.get("open"), "High": q.get("high"),
                       "Low": q.get("low"), "Close": q.get("close"),
                       "Volume": q.get("volume")}, index=idx)
    _attach_quote_units(df, meta)
    adj = (ind.get("adjclose") or [{}])[0].get("adjclose")
    adj = None if adj is None else np.asarray(adj, dtype=float)
    divs, splits = _chart_events(res, tz, "dividends"), _chart_events(res, tz, "splits")
    if start is not None or end is not None:
        lo, hi = (None if x is None else _bound_on_index(x, tz, daily) for x in (start, end))

        def inside(ix):
            return (ix >= lo if lo is not None else True) & (ix < hi if hi is not None else True)
        keep = np.asarray(inside(idx), dtype=bool)
        df, idx = df[keep], idx[keep]
        adj = None if adj is None else adj[keep]
        # Events are on session dates, the clock of daily bars only; intraday bars drop an event on a
        # date the trimmed window has no bar for (_with_actions).
        if daily:
            divs, splits = (ev[np.asarray(inside(ev.index), dtype=bool)] for ev in (divs, splits))
    if not auto_adjust:  # yfinance's raw frame: Yahoo's close as Close, adjclose beside it
        df.insert(4, "Adj Close", df["Close"] if adj is None else pd.Series(adj, index=idx))
    elif _london_daily(ticker, interval):  # Yahoo's .L factor is wrong: rebuild it (see above)
        df = dividend_adjust_ohlc(_repair_quote_prices(df, ticker), divs)
    elif adj is not None:  # auto_adjust: scale OHLC by adjclose/close, close := adjclose
        adj_s = pd.Series(adj, index=idx)
        ratio = (adj_s / df["Close"]).replace([np.inf, -np.inf], np.nan)
        for c in ("Open", "High", "Low"):
            df[c] = df[c] * ratio
        df["Close"] = adj_s
    df = df.dropna(how="all")
    return _with_actions(df, divs, splits, tz, interval) if actions else df

def _drop_unconfirmed_weekend_row(df):
    """Drop trailing Sat/Sun rows from a daily-bar frame. FX crosses (`=X`) trade
    through the weekend edge (Asia opens Sunday evening ET), and Yahoo can append
    that still-forming reopen print as a "daily" bar dated to the weekend day it
    started on -- flat OHLC, zero volume, and not a confirmed close. Seen live:
    JPY=X carrying a Sunday row 1.7% off the prior Friday close, which fed through
    every downstream technical indicator as if it were real. No confirmed daily
    session for any ticker in this codebase (equities, ETFs, indices) ever falls
    on a weekend, so this is a no-op for everything except FX."""
    while len(df) and df.index[-1].weekday() >= 5:
        df = df.iloc[:-1]
    return df


# Yahoo's daily `=X` bars close one session late. The row dated D carries as its Close the print at the
# start of London day D (within 5bp of the same row's Open on 98% of rows), while its High and Low span
# day D itself (within ~1bp of the hourly bars' range over that day); the rate at the end of session D
# is the next row's Close. Measured against equity closes and, on 2026-12-31, Yahoo's own hourly bars:
#   corr(FXB returns, GBPUSD=X returns) = +0.064 same-day vs +0.875 against the next row
#   tracking error of GLD-converted-to-GBP against GBP-quoted SGLN.L:
#     no conversion 13.97% | same row 16.11% | next row 11.68% | previous row 15.28%
#   gap to the rate at the 16:00 New York close on D, median over a year (JPY=X, GBPUSD=X, EURUSD=X):
#     next row's Close 4-6bp | the row's own Close 19-26bp
# Converting at the row's own date is WORSE THAN NOT CONVERTING AT ALL: it left beta_UUP at -0.02
# (t_NW = -0.37) where the aligned value is +0.333 (t_NW = +3.37). Read as dated, a pair also fires a
# Trigger a session late: JPY=X's close below 159.6 after the 2026-07-31 session sat on the 08-03 row.
def _fx_close_on_its_session(df, ticker, interval):
    """Daily bars of an FX pair (`=X`) with each Close moved back onto the session it ends: row D takes
    the next row's Close. The newest row's Close is Yahoo's latest print, still moving while that day
    trades, so the row before it takes the newest row's Open, the print that day started from, and
    the newest row keeps its own. High and Low widen to take in the moved Close. Any other symbol or
    interval comes back as it is."""
    if interval != "1d" or not str(ticker).upper().endswith("=X") or len(df) < 2 or "Close" not in df.columns:
        return df
    out = df.copy()
    close = out["Close"].shift(-1)
    newest_open = out["Open"].iloc[-1] if "Open" in out.columns else float("nan")
    if pd.notna(newest_open):
        close.iloc[-2] = newest_open
    close.iloc[-1] = out["Close"].iloc[-1]
    out["Close"] = close
    if "High" in out.columns:
        out["High"] = out[["High", "Close"]].max(axis=1)
    if "Low" in out.columns:
        out["Low"] = out[["Low", "Close"]].min(axis=1)
    out.attrs.update(df.attrs)
    return out

# --- Price-history fallback chain ------------------------------------------
# yfinance -> keyless Yahoo chart (urllib) -> IBKR bars staged by the CIO through the read-only
# connector (tools/ibkr_prices.py) -> OpenBB keyless providers (optional install). Legs 3 and 4
# never serve FX (=X; fx_data has its own FRED fallback and _fx_close_on_its_session corrects a
# Yahoo-only stamp), futures (=F) or deferred-contract codes, and only daily bars.

_PERIOD_DAYS = {"1d": 2, "5d": 7, "1mo": 31, "3mo": 93, "6mo": 186, "1y": 366, "2y": 731,
                "3y": 1096, "5y": 1827, "10y": 3653}
_DEFERRED_FUT = (".CMX", ".NYM", ".CBT", ".CME", ".NYB", ".MGE")


def _no_price_fallback(ticker):
    t = str(ticker).upper()
    return t.endswith("=X") or t.endswith("=F") or t.endswith(_DEFERRED_FUT)


def period_start(period, end):
    """First date a yfinance-style `period` covers, counting back from `end`; None = all history."""
    end = pd.Timestamp(end)
    if period == "ytd":
        return pd.Timestamp(end.year, 1, 1)
    days = _PERIOD_DAYS.get(period)
    return None if days is None else end - pd.Timedelta(days=days)


def ibkr_prices_dir():
    d = os.path.join(_cache_dir(), "ibkr-prices")
    os.makedirs(d, exist_ok=True)
    return d


def ibkr_prices_file(symbol):
    import re
    return os.path.join(ibkr_prices_dir(), re.sub(r"[^A-Za-z0-9._^=-]", "_", str(symbol)) + ".json")


def _ibkr_staged(ticker, period="2y", interval="1d", traded=False):
    """Daily bars the CIO staged from the IBKR connector (tools/ibkr_prices.py ingest), already in
    Yahoo units and dividend-adjusted, or as they traded with `traded`. None when absent; ValueError when
    stale, or when `traded` is asked of a file that kept only the adjusted bars."""
    if interval != "1d" or _no_price_fallback(ticker):
        return None
    path = ibkr_prices_file(ticker)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        rec = json.load(fh)
    kept = "traded_bars" if traded and rec.get("dividends_applied") else "bars"
    if kept == "traded_bars" and kept not in rec:
        raise ValueError("staged IBKR bars hold dividend-adjusted prices only; re-stage them")
    bars = pd.DataFrame(rec.get(kept) or [])
    if bars.empty:
        return None
    bars.index = pd.to_datetime(bars.pop("date"))
    df = bars.rename(columns=str.capitalize)[["Open", "High", "Low", "Close", "Volume"]].sort_index()
    max_age = float(os.environ.get("IC_IBKR_STAGED_MAX_AGE_DAYS", "4"))
    age = (pd.Timestamp.today().normalize() - df.index[-1]).days
    if age > max_age:
        raise ValueError(f"staged IBKR bars are {age} days old (> {max_age:g}); re-stage them")
    first = period_start(period, df.index[-1])
    out = df[df.index >= first] if first is not None else df
    out.attrs.update({"price_source": "ibkr_staged", "coverage_start": str(df.index[0].date()),
                      "contract_id": rec.get("contract_id"), "quote_units": rec.get("quote_units"),
                      "adjusted": "splits only (no dividend adjustment)" if traded else rec.get("adjusted")})
    return out


def _openbb_leg(ticker, period="2y", interval="1d"):
    if interval != "1d" or _no_price_fallback(ticker):
        return None
    import importlib.util
    if importlib.util.find_spec("openbb_bridge") is None:
        return None
    import openbb_bridge
    return openbb_bridge.price_history(ticker, period)


def _as_traded(raw, ticker, interval):
    """Yahoo's auto_adjust=False frame (split-adjusted closes) with the columns auto_adjust=True gives."""
    raw = raw.drop(columns=["Adj Close"], errors="ignore")
    return _repair_quote_prices(raw, ticker) if _london_daily(ticker, interval) else raw


def _as_quoted(df):
    """Yahoo sends a 231.8 close as the 32-bit float 231.8000030517578, which is above a level of 231.8.
    Every price that is exactly a 32-bit float becomes the shortest decimal that rounds to it."""
    out = df.copy()
    for c in ("Open", "High", "Low", "Close"):
        if c in out.columns:
            px = out[c].to_numpy(dtype=float)
            sent = px.astype(np.float32)
            out[c] = np.where(sent == px, [float(str(x)) for x in sent], px)
    return out


def _yf_leg(ticker, period, interval, traded=False):
    import yfinance as yf
    if not traded and not _london_daily(ticker, interval):
        return yf.Ticker(ticker).history(period=period, interval=interval, auto_adjust=True)
    raw = yf.Ticker(ticker).history(period=period, interval=interval, auto_adjust=False)
    if raw is None or raw.empty:
        return raw
    raw = _as_traded(raw, ticker, interval)
    return raw if traded else dividend_adjust_ohlc(raw, raw.get("Dividends"))


def _chart_leg(ticker, period, interval, traded=False):
    if not traded:
        return _yahoo_chart_fallback(ticker, period, interval)
    return _as_traded(_yahoo_chart_fallback(ticker, period, interval, auto_adjust=False), ticker, interval)


def _is_net_error(e):
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500 or e.code == 429
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError))


def _record_needed(ticker, period):
    """Best-effort: remember a symbol no leg could price, for `ibkr_prices.py need`. Never raises."""
    if _no_price_fallback(ticker):
        return
    try:
        path = os.path.join(ibkr_prices_dir(), "_needed.json")
        try:
            with open(path, encoding="utf-8") as fh:
                rec = json.load(fh)
        except Exception:
            rec = {}
        ent = rec.setdefault(str(ticker), {"periods": []})
        if period not in ent["periods"]:
            ent["periods"].append(period)
        ent["last_failed_utc"] = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
        fd, tmp = tempfile.mkstemp(dir=ibkr_prices_dir())
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        pass


def yf_history(ticker, period="2y", interval="1d"):
    """Price history, Yahoo-shaped (auto-adjusted OHLCV, tz-naive session dates). Cached + retried.
    These are prices for returns: each dividend lowers every close before it, so a price someone wrote down
    (a level, a stop, a target) is compared with traded_history instead.
    The Yahoo legs include dividends and split ratios when available.
    Daily .L bars carry a dividend factor rebuilt from Yahoo's dividend series, not Yahoo's own
    (which applies pence dividends at 1/100: see dividend_adjust_ohlc). Daily FX pair (=X) bars carry
    the Close of the session they are dated on, which Yahoo stamps a row late (_fx_close_on_its_session),
    so a pair and an equity close on the same date are the same moment, for every tool.

    Legs in order: yfinance, the keyless Yahoo chart API over urllib, IBKR bars staged through the
    connector, OpenBB keyless providers. London quote units travel with their bars in
    df.attrs["quote_units"] when supplied by the serving leg. The leg is in df.attrs["price_source"]; a
    non-Yahoo leg also prints one line to stderr. When every leg fails: if a leg hit a network
    error that error is re-raised (so the retry absorbs a transient blip); otherwise ValueError,
    which is neither retried nor cached, and the symbol is recorded for `ibkr_prices.py need`."""
    return _price_history(ticker, period, interval)


def traded_history(ticker, period="2y", interval="1d"):
    """yf_history's frame at the prices that traded: adjusted for splits, not for dividends, and written as
    quoted (_as_quoted). Same legs, session dates and repairs."""
    return _as_quoted(_price_history(ticker, period, interval, traded=True))


def split_events(frame):
    """Split events of a Yahoo-shaped frame as a Series indexed by ex-date (new shares per old share),
    positive events only. Reads the frame's Stock Splits column, or attrs['stock_splits'] (stored as a plain
    {ISO date: ratio} dict so pandas attrs comparisons stay boolean) recorded before an event-only row with
    no Close was dropped; an empty Series when the frame carries none."""
    if frame is None:
        return pd.Series(dtype=float)
    ev = (getattr(frame, "attrs", None) or {}).get("stock_splits")
    if ev is None and getattr(frame, "columns", None) is not None and "Stock Splits" in frame.columns:
        ev = frame["Stock Splits"]
    if ev is None or (isinstance(ev, dict) and not ev):
        return pd.Series(dtype=float)
    vals = pd.to_numeric(pd.Series(ev), errors="coerce")
    vals = vals[(vals > 0) & np.isfinite(vals)]
    if len(vals):
        idx = pd.to_datetime(vals.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        vals.index = idx
    return vals


def split_factor_after(splits, day):
    """Product of split ratios dated after `day` (date, ISO string or Timestamp) in a split-events Series;
    1.0 when there is none. Yahoo restates earlier closes for splits through the end of the fetched series,
    so a price written on `day` is divided by this to sit on the same share basis as those closes."""
    if splits is None or len(splits) == 0:
        return 1.0
    s = pd.to_numeric(pd.Series(splits), errors="coerce")
    idx = pd.to_datetime(s.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    s.index = idx
    sel = s[(s.index > pd.Timestamp(day)) & (s > 0) & np.isfinite(s)]
    factor = float(sel.prod()) if len(sel) else 1.0
    return factor if 0 < factor < np.inf else 1.0


def _price_history(ticker, period, interval, traded=False):
    want = (ticker, period, interval) + ((True,) if traded else ())

    def _fetch():
        tried, net_err = [], None
        legs = (("yfinance", lambda: _yf_leg(*want)),
                ("yahoo_chart", lambda: _chart_leg(*want)),
                ("ibkr_staged", lambda: _ibkr_staged(*want)),
                ("openbb", lambda: _openbb_leg(ticker, period, interval)))
        for name, leg in legs:
            try:
                df = leg()
            except Exception as e:
                if name != "yfinance" and net_err is None and _is_net_error(e):
                    net_err = e  # yfinance's own transport failures were always just "try the next leg"
                tried.append(f"{name}: {type(e).__name__}: {str(e)[:90]}")
                continue
            if df is None or getattr(df, "empty", True):
                tried.append(f"{name}: no data")
                continue
            attrs = dict(getattr(df, "attrs", {}) or {})
            if getattr(df.index, "tz", None) is not None:
                df.index = df.index.tz_localize(None)
            if interval == "1d":
                df = _drop_unconfirmed_weekend_row(df)
            if df.empty:
                tried.append(f"{name}: no confirmed bars")
                continue
            df.attrs.update(attrs)
            df.attrs["price_source"] = attrs.get("price_source") or name
            if name not in ("yfinance", "yahoo_chart"):
                print(f"[price] {ticker} {period}: served by {df.attrs['price_source']} "
                      f"(Yahoo legs failed: {'; '.join(tried)[:200]})", file=sys.stderr)
            return df
        _record_needed(ticker, period)
        if net_err is not None:
            raise net_err
        raise ValueError(f"No price data for {ticker}; tried {'; '.join(tried)}; "
                         "stage IBKR bars: python3 tools/ibkr_prices.py need")
    key = f"{ticker}|{period}|{interval}"
    if venue_suffix(ticker) == "L":
        key += "|quote-units"
    if traded:
        key += "|traded"
    elif _london_daily(ticker, interval):
        key += "|div-rebuilt|units-repaired"  # never serve a cached frame carrying Yahoo's 1/100 London factor
    df = _cached("yf", key, lambda: _retry(_fetch, no_retry=(ValueError,)))
    # Keep split events in attrs before any clean-up drops an event-only row, so a Close series taken from
    # this frame still puts a pre-split typed level on the same share basis as its closes.
    if "Stock Splits" in df.columns:
        df.attrs["stock_splits"] = {d.strftime("%Y-%m-%d"): float(v)
                                    for d, v in split_events(df).items()}
    # Yahoo can append the still-forming live bar on top of the same day's daily
    # bar (seen on DRO.AX across the AEST->AEDT switch) -> duplicate date labels
    # that break every reindex/align downstream. Keep the latest print. Applied
    # outside the cache so already-cached frames are cleaned too.
    if df.index.has_duplicates:
        attrs = dict(df.attrs)
        df = df[~df.index.duplicated(keep="last")]
        df.attrs.update(attrs)
    # Yahoo can also return the current session as a bar with volume but no prices
    # (seen on 9988.HK), which turns every "last price" statistic into NaN.
    if "Close" in df.columns and df["Close"].isna().any():
        attrs = dict(df.attrs)
        df = df[df["Close"].notna()]
        df.attrs.update(attrs)
    # On read, outside the cache, after the clean-up above: the cache keeps Yahoo's rows as served, so
    # every frame is corrected once, whenever it was cached.
    df = _fx_close_on_its_session(df, ticker, interval)
    return repair_consolidations(df, ticker)

def realized_vol_ann(returns, window=None):
    """Annualized realized volatility from a daily-return series. Uses the trailing
    `window` observations (e.g. 63 = one quarter), or the full series if window is None.
    Single source of truth so every tool reports vol over an explicit, consistent window."""
    r = returns.tail(window) if window else returns
    return float(r.std() * np.sqrt(252))


# --- FX: quote currency of a yahoo symbol, and conversion to a book's base currency ---------
# Yahoo quotes each listing in its venue's currency. A book denominated in GBP is exposed to
# BOTH the local price move and the FX move, so any book-level regression, covariance or tail
# statistic must be computed on base-currency returns. Regressing local-currency returns on
# USD-denominated factors silently strips the FX leg out -- which is how a ~66%-USD book came
# to report beta_UUP = -0.05 (see an earlier portfolio snapshot's appendix).
_VENUE_CCY = {
    "AS": "EUR",  "DE": "EUR",  "PA": "EUR",  "MI": "EUR",  "MC": "EUR",
    "BR": "EUR",  "LS": "EUR",  "VI": "EUR",  "HE": "EUR",  "AX": "AUD",  "NZ": "NZD",
    "HK": "HKD",  "KS": "KRW",  "KQ": "KRW",  "T": "JPY",   "TO": "CAD",  "V": "CAD",
    "SW": "CHF",  "ST": "SEK",  "OL": "NOK",  "CO": "DKK",  "SI": "SGD",  "TW": "TWD",
    "NS": "INR",  "BO": "INR",  "SA": "BRL",  "MX": "MXN",  "JO": "ZAR",  "TA": "ILS",
    "SS": "CNY",  "SZ": "CNY",  "IS": "TRY",  "F": "EUR",   "SG": "EUR",  "MU": "EUR",
    "WA": "PLN",  "SR": "SAR",
}


# yfinance `sector` string -> US SPDR select-sector ETF. ONE copy (sector_screen and market_data
# each used to carry their own). Non-US names take their benchmark from config/peers.json.
SECTOR_ETF = {
    "Technology": "XLK", "Financial Services": "XLF", "Healthcare": "XLV",
    "Energy": "XLE", "Industrials": "XLI", "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP", "Basic Materials": "XLB", "Real Estate": "XLRE",
    "Utilities": "XLU", "Communication Services": "XLC",
}


def venue_suffix(yahoo_symbol):
    """'ENR.DE' -> 'DE', 'NVDA' -> '', 'BRK-B' -> ''. FX / index / futures symbols -> ''."""
    s = str(yahoo_symbol)
    if s.endswith("=X") or s.startswith("^") or s.endswith("=F") or "." not in s:
        return ""
    return s.rsplit(".", 1)[1].upper()


def transaction_tax_rate(costs, suffix, side):
    """Statutory transaction tax (fraction of value) on one leg, from costs['transaction_tax'].

    `suffix` is the venue suffix ('' = US), `side` 'buy' or 'sell'. 0.0 when the table, the suffix
    or the leg is absent. UK SDRT lives in costs['stamp_duty'], not here. Pure."""
    e = ((costs.get("transaction_tax") or {}).get("by_suffix") or {}).get(suffix or "")
    if not e or str(side).lower() not in ("buy", "sell"):
        return 0.0
    return float(e["rate"]) if e.get("side") in (str(side).lower(), "both") else 0.0


def transaction_tax_entry(costs, suffix):
    """The table entry for a suffix (or None), for notes and verification status."""
    return ((costs.get("transaction_tax") or {}).get("by_suffix") or {}).get(suffix or "")


def fx_pair(yahoo_symbol):
    """(base, quote) of a Yahoo FX pair symbol, else None. Yahoo writes a pair as BASEQUOTE=X, the price
    of one unit of the base in the quote currency, and a bare XXX=X as USD/XXX: JPY=X is USD/JPY, yen
    per dollar, so it rises when the yen falls."""
    s = str(yahoo_symbol).upper()
    code = s[:-2] if s.endswith("=X") else ""
    if len(code) == 3 and code.isalpha():
        return "USD", code
    if len(code) == 6 and code.isalpha():
        return code[:3], code[3:]
    return None


def _attach_quote_units(frame, metadata):
    unit = (metadata or {}).get("currency")
    if isinstance(unit, str):
        frame.attrs["quote_units"] = "GBp" if unit in ("GBp", "GBX") else unit


def _repair_quote_prices(frame, ticker):
    return repair_pence_flips(frame) if quote_units(ticker, frame) == "GBp" else frame


def quote_units(yahoo_symbol, prices=None):
    """Units of this price series. A London venue does not identify its currency or scale.

    London units come only from the source that served the bars, or are unknown (None).
    For other venues retain the existing suffix convention; an FX pair uses its quote leg.
    """
    suffix = venue_suffix(yahoo_symbol)
    if suffix == "L":
        unit = getattr(prices, "attrs", {}).get("quote_units")
        if unit in ("GBp", "GBX"):
            return "GBp"
        if isinstance(unit, str) and unit in _MINOR_TO_MAJOR:
            return unit
        return unit.upper() if isinstance(unit, str) and len(unit) == 3 and unit.isascii() and unit.isalpha() else None
    pair = fx_pair(yahoo_symbol)
    return pair[1] if pair else _VENUE_CCY.get(suffix, "USD")


def quote_currency(yahoo_symbol, prices=None):
    """Major currency for FX conversion; GBp prices have GBP exposure."""
    unit = quote_units(yahoo_symbol, prices)
    return _MINOR_TO_MAJOR.get(unit, (unit, 1.0))[0]


# Cluster (config/taxonomy.json) of a directly held bond the taxonomy does not name.
BOND_CLUSTER = "rates_duration"

# --- IBKR contract symbol -> Yahoo symbol: the ONE canonical map -----------------------------
# portfolio_context, portfolio_opt and book_scenario each used to hand-roll their own copy and
# they disagreed (HY9H was .KS / .DE / .SG). The foreign lines are the ones that matter: an
# EUR-quoted Stuttgart/Frankfurt line is NOT the primary listing and must not be priced as one.
# HY9H is the SK hynix GDR (EUR lines on Stuttgart/Frankfurt/Munich); the GDR trades ~1:1 with
# the KRX common, and HY9H.F/.SG/.MU all return the same composite EUR series while HY9H.DE
# returns nothing, so the KRX common (000660.KS) is the price/risk series (the FX leg is added
# by to_base_prices from the .KS suffix). Bare "RR"/"ENR" are the forms other books use.
IBKR_YAHOO = {
    "6232": "6232.T", "1024": "1024.HK",
    "AEM": "AEM", "AMZN": "AMZN", "ASML": "ASML.AS", "AZN": "AZN", "BABA": "BABA",
    "BARC": "BARC.L", "BE": "BE", "COFF": "COFF.L", "COHR": "COHR", "CRWD": "CRWD", "FCX": "FCX",
    "GLW": "GLW", "GOOGL": "GOOGL", "GRAB": "GRAB", "IBTM": "IBTM.L", "IGLS": "IGLS.L", "IGLT": "IGLT.L",
    "HY9H": "000660.KS", "IAG": "IAG.L", "IONQ": "IONQ", "LAC": "LAC",
    "LAR": "LAR", "META": "META", "NBIS": "NBIS", "NNND": "0700.HK", "NVDA": "NVDA",
    "OKLO": "OKLO", "PLS": "PLS.AX", "RHM": "RHM.DE", "RR.": "RR.L", "RR": "RR.L",
    "RVMD": "RVMD", "SGLN": "SGLN.L", "SPCX": "SPCX", "SU": "SU.PA", "KER": "KER.PA", "TLN": "TLN",
    "TMDX": "TMDX", "VKTX": "VKTX", "WEAT": "WEAT.L", "ZEAL": "ZEAL.CO",
    "ENR": "ENR.DE", "MU": "MU", "SNDK": "SNDK", "WDC": "WDC", "STX": "STX",
    "005930": "005930.KS",   # Samsung KRX code as IBKR shows it
    # LSE and Borsa Italiana lines. Each checked against the book mark on 2026-11-17 (the .L
    # lines quote in pence). Bare "HLN" on Yahoo is the NYSE ADR in USD, not the line IBKR holds.
    "HLN": "HLN.L", "CSH2": "CSH2.L", "ITKY": "ITKY.L", "SEML": "SEML.MI",
    # LSE lines the decision log names by their bare code, which Yahoo does not know. Not held, so
    # checked against Yahoo's name and currency on 2026-12-31: CTCE.L is iShares MSCI China Tech in
    # GBP; LJPY.L is WisdomTree Long JPY Short USD in USD, IBKR contract 79000381.
    "CTCE": "CTCE.L", "LJPY": "LJPY.L",
    # Traded lines whose fill-time code Yahoo does not know. Each checked on 2026-12-31 against Yahoo's
    # name and currency and the day's range around its fills. The USD London lines are filled in USD;
    # HMCH.L is HMCD's GBp line and DTLA.L IDTL's accumulating class. BYD's H shares have no Xetra line
    # (BY6.DE): the fill price lies in Frankfurt's range, not Munich's or Duesseldorf's. CSG N.V. is CSG on
    # Euronext Amsterdam; CSG.F is CMS Energy.
    "CRUD": "CRUD.L", "UGAS": "UGAS.L", "HMCD": "HMCD.L", "IDTL": "IDTL.L",
    "BY6": "BY6.F", "CSG1": "CSG.AS",
}


def yahoo_symbol(ibkr_ticker):
    """IBKR contract symbol -> Yahoo symbol (identity when not in IBKR_YAHOO)."""
    return IBKR_YAHOO.get(ibkr_ticker, ibkr_ticker)


def listing_yahoo(symbol, stored=None):
    """Yahoo code to read a fill's prices under: the map, then the code stored on the fill, then the symbol.

    The map misses lines whose only code is the one stored when the fill was taken (LTR.AX, EQNR.OL). Reading
    the bare symbol then asks for a different listing, or for none."""
    mapped = IBKR_YAHOO.get(symbol)
    if mapped:
        return mapped
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    return yahoo_symbol(symbol)


def row_yahoo(row):
    """Yahoo symbol for a book row. The row's own `yahoo` wins unless it only repeats the ticker,
    which is what a snapshot records for a line that was unmapped when it was taken; then the
    current IBKR_YAHOO map decides, so old snapshots pick up mappings added later."""
    tk = row.get("ticker") or row.get("symbol")
    y = row.get("yahoo") or tk
    return IBKR_YAHOO.get(tk, y) if y == tk else y


def _dedupe_index(s):
    """Yahoo's FX endpoints intermittently return duplicate dates, which makes any
    pandas align/reindex against them raise. Keep the last observation per timestamp."""
    if s.index.has_duplicates:
        s = s[~s.index.duplicated(keep="last")]
    return s.sort_index()


_FX_MIN_QUOTE = 0.01   # below this, a 6dp Yahoo quote has lost too many significant figures


def fx_series(ccy, base, period="2y"):
    """Daily series converting 1 unit of `ccy` into `base`. Returns None when ccy == base.

    Prefers whichever of the two pairs Yahoo quotes with usable precision. Yahoo reports FX to
    ~6 decimal places, so a genuinely small rate is destroyed by rounding: KRWGBP=X comes back
    ranging 0.000005-0.000518 (a spurious 100x range) where the true rate is ~0.000524, while
    the inverse GBPKRW=X is clean at 1865-2072. Taking the direct pair on faith produced a
    +10,598% one-day "return" on the SK Hynix line and 99.7% of the book's measured risk.

    Raises if neither pair resolves, so a missing rate is a loud failure rather than a silent
    1.0 that would misstate the exposure.
    """
    return _fx_series_via(None, ccy, base, period)


def _fx_series_via(fetch, ccy, base, period):
    """Body of fx_series with an injectable `fetch(symbol, period) -> Close Series` (tests, and
    fx_rate). fetch=None uses yf_history looked up at call time."""
    ccy, base = ccy.upper(), base.upper()
    if ccy == base:
        return None
    if fetch is None:
        def fetch(sym, per):
            return yf_history(sym, period=per)["Close"]

    direct = inverse = None
    try:
        direct = _dedupe_index(fetch(f"{ccy}{base}=X", period))
    except Exception:
        pass
    if direct is not None and float(direct.median()) >= _FX_MIN_QUOTE:
        return direct
    try:
        inverse = _dedupe_index(fetch(f"{base}{ccy}=X", period))
    except Exception:
        pass
    if inverse is not None:
        return 1.0 / inverse
    # The direct pair is all that resolved. If it failed the precision gate it is the known-bad
    # series -- returning it would silently reintroduce the fake move this gate exists to catch,
    # and only on the runs where the inverse fetch happens to fail. Fail loudly instead.
    if direct is not None:
        raise ValueError(
            f"{ccy}->{base}: direct pair quotes below {_FX_MIN_QUOTE} (median "
            f"{float(direct.median()):.3g}) so has lost precision, and the inverse "
            f"{base}{ccy}=X did not resolve; refusing to return a known-degraded rate")
    raise ValueError(f"no FX series for {ccy}->{base}")


def to_base_prices(price, yahoo_symbol, base, period="2y"):
    """Convert a local-currency price series to `base`, aligning on the intersection of dates.

    Returns the converted series. If the symbol already quotes in `base`, returns it unchanged.
    The FX rows come from yf_history already dated on the session they close, so no shift is applied
    here; they are forward-filled onto the equity's calendar: a venue holiday in the FX series must not
    delete an equity observation, which would silently shrink the regression sample.
    """
    ccy = quote_currency(yahoo_symbol, price)
    if ccy is None:
        raise ValueError(f"{yahoo_symbol}: quote currency missing from price source")
    fx = fx_series(ccy, base, period=period)
    if fx is None:
        return price
    price = _dedupe_index(price)
    aligned = fx.reindex(price.index.union(fx.index)).ffill().reindex(price.index)
    return (price * aligned).dropna()


# Minor-unit currency codes Yahoo uses for quotes -> (major currency, scale into the major unit).
# Case-sensitive on purpose (see _MINOR_UNIT_QUOTES): "GBp" is pence, "GBP" is pounds.
_MINOR_TO_MAJOR = {"GBp": ("GBP", 0.01), "GBX": ("GBP", 0.01), "ZAc": ("ZAR", 0.01), "ILA": ("ILS", 0.01)}


def fx_rate(ccy, base="GBP", asof=None, errs=None, fetch=None):
    """ONE spot-rate helper: amount_in_base = amount_in_ccy * fx_rate(ccy, base).

    Same guarded conventions as to_base_prices (fx_series precision gate: the inverse pair is
    used when the direct quote has lost significant figures, and a known-degraded series is never
    returned; FX rows dated on the session they close, as yf_history serves them). Handles minor units:
    "GBp"/"GBX" (pence) -> 0.01 x the GBP rate, "ZAc", "ILA" likewise.

    asof=None -> the latest print (current spot). asof="YYYY-MM-DD" -> the rate contemporaneous
    with the equity close on that date (the last FX row at or before asof).

    Returns None on ANY failure (unknown currency, no series, degraded series) and appends a gap
    message to `errs`; callers must carry that as a gap/warning, never substitute 0 or 1.0.
    `fetch(symbol, period) -> Close Series` is injectable for offline tests.
    """
    try:
        if not ccy or not base:
            raise ValueError("unknown currency")
        scale = 1.0
        if ccy in _MINOR_TO_MAJOR:
            ccy, scale = _MINOR_TO_MAJOR[ccy][0], _MINOR_TO_MAJOR[ccy][1]
        ccy, base = str(ccy).upper(), str(base).upper()
        if ccy == base:
            return scale
        fx = _fx_series_via(fetch, ccy, base, "5d" if asof is None else "2y")
        ser = fx.dropna()
        if asof is not None:
            ser = ser[ser.index <= pd.Timestamp(asof)]
        if not len(ser):
            raise ValueError("no FX observation")
        rate = float(ser.iloc[-1])
        if not (rate == rate and rate > 0):
            raise ValueError(f"non-positive FX rate {rate}")
        return rate * scale
    except Exception as e:  # noqa: BLE001 -- a failed conversion is a gap for the caller to surface
        if errs is not None:
            errs.append(f"fx {ccy}->{base}: {e}")
        return None


def yf_statements(ticker):
    """Return (income_stmt, balance_sheet, cashflow) annual DataFrames (most recent col first)."""
    import yfinance as yf
    t = yf.Ticker(ticker)
    return t.income_stmt, t.balance_sheet, t.cashflow


def _install_yahoo_urllib_shim():
    """Route yfinance's ``.info`` / statements / recommendations / ``.history``
    through the urllib transport (``yahoo_urllib``) because curl_cffi's TLS gets
    reset behind the egress proxy. Idempotent; no-ops if yfinance/yahoo_urllib
    aren't importable. Called once at module import so every tool that does
    ``from common import ...`` gets the patched yfinance for free."""
    try:
        import yfinance as yf
        import yahoo_urllib as Y
    except Exception:
        return
    T = yf.Ticker
    if getattr(T, "_ic_urllib_shim", False):
        return

    def _sym(self):
        return getattr(self, "ticker", None) or getattr(self, "_ticker", None)

    def _stmts(self):
        cached = self.__dict__.get("_ic_stmts")
        if cached is None:
            cached = Y.get_statements(_sym(self))
            self.__dict__["_ic_stmts"] = cached
        return cached

    T.info = property(lambda self: Y.get_info(_sym(self)))
    T.get_info = lambda self, *a, **k: Y.get_info(_sym(self))
    T.income_stmt = property(lambda self: _stmts(self)[0])
    T.financials = property(lambda self: _stmts(self)[0])
    T.get_income_stmt = lambda self, *a, **k: _stmts(self)[0]
    T.balance_sheet = property(lambda self: _stmts(self)[1])
    T.balancesheet = property(lambda self: _stmts(self)[1])
    T.get_balance_sheet = lambda self, *a, **k: _stmts(self)[1]
    T.cashflow = property(lambda self: _stmts(self)[2])
    T.cash_flow = property(lambda self: _stmts(self)[2])
    T.get_cashflow = lambda self, *a, **k: _stmts(self)[2]
    T.recommendations = property(lambda self: Y.get_recommendations(_sym(self)))
    # Without this, tools/dividend_analysis.py returns "no dividend history" for every
    # ticker — yfinance's own `.dividends` goes through the curl_cffi path the proxy resets,
    # and the shim patched everything around it. Found by the `income` seat on 2026-07-29,
    # which had to re-implement the whole tool against the chart endpoint to do its job.
    T.dividends = property(lambda self: Y.get_dividends(_sym(self)))
    T.get_dividends = lambda self, *a, **k: Y.get_dividends(_sym(self))

    _orig_hist = T.history

    # yfinance's own leading parameters, in its order, for reading a positional call.
    hist_args = ("period", "interval", "start", "end", "prepost", "actions", "auto_adjust")

    def _history(self, *a, **k):
        # The caller's arguments go on untouched: yfinance raises on a period beside both start
        # and end, and reads a period beside one of them as the window's length.
        try:
            df = _orig_hist(self, *a, **k)
            if df is not None and not df.empty:
                if venue_suffix(_sym(self)) == "L":
                    _attach_quote_units(df, getattr(self, "history_metadata", None))
                return df
        except Exception:
            pass
        kw = dict(zip(hist_args, a), **k)
        try:
            start, end = _history_window(kw.get("period"), kw.get("start"), kw.get("end"))
            return _yahoo_chart_fallback(_sym(self), kw.get("period") or "1mo",
                                         kw.get("interval") or "1d", start, end,
                                         auto_adjust=kw.get("auto_adjust", True), actions=kw.get("actions", True))
        except Exception:
            return pd.DataFrame()

    T.history = _history
    T._ic_urllib_shim = True


_install_yahoo_urllib_shim()

def stmt_row(df, names, n=1):
    """Pull a statement row by trying each alias in `names`; return the first `n` columns
    (most recent first) as a list of floats, NaN/missing -> None. Always length n.

    yfinance row labels drift between tickers/versions, so callers pass an alias list
    (same pattern as market_data.financial_trends and credit_tools._row)."""
    if df is not None and getattr(df, "empty", True) is False:
        for nm in names:
            if nm in df.index:
                vals = list(df.loc[nm].values)[:n]
                out = [None if (v is None or (isinstance(v, float) and np.isnan(v))) else float(v)
                       for v in vals]
                out += [None] * (n - len(out))
                return out
    return [None] * n

def stmt_val(df, names, idx=0):
    """Single value: alias lookup at column idx (0 = most recent). None if absent."""
    return stmt_row(df, names, n=idx + 1)[idx]


# Yahoo quotes some venues in the MINOR currency unit while statements are reported in the
# major one. Keys are case-sensitive on purpose: Yahoo's pence code is "GBp", which differs
# from real pounds "GBP" only by case, so an .upper() here would silently divide every
# GBP-quoted name by 100.
_MINOR_UNIT_QUOTES = {
    "GBp": 0.01,   # LSE quotes pence, statements in pounds
    "GBX": 0.01,   # same, alternate code
    "ZAc": 0.01,   # JSE quotes cents
    "ILA": 0.01,   # TASE quotes agorot
}

def minor_unit_scale(info):
    """Multiplier converting a Yahoo quote into the major currency unit its statements use.

    Any per-share value derived from a balance sheet (RIM, ICC, DCF) is 100x out against a
    raw LSE quote unless this is applied — the classic UK valuation error. Mirrors the
    marketCap convention already used in yahoo_urllib. Returns 1.0 for normal venues.

    NOTE this fixes the unit only, never the currency: an LSE name that REPORTS in USD
    (HSBC, Standard Chartered) still needs an explicit FX conversion on top."""
    return _MINOR_UNIT_QUOTES.get((info or {}).get("currency") or "", 1.0)

def quote_price(info, price_scale=1.0):
    """Live price expressed in the statements' currency unit.

    `price_scale` is the caller's optional FX factor for the cross-currency case above
    (e.g. pass GBPUSD spot for HSBA.L, which quotes in pence but reports in USD)."""
    px = (info or {}).get("currentPrice") or (info or {}).get("regularMarketPrice")
    if px is None:
        return None
    return float(px) * minor_unit_scale(info) * (price_scale or 1.0)

# --- Non-FRED fetch + graceful-degradation + numpy-only stats (macro pack helpers) ---

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

def fetch_csv(url, **kw):
    """Fetch a CSV from a non-FRED URL with a browser User-Agent (many gov sites 403
    pandas' default agent). Returns a DataFrame. Raises on failure — wrap with safe()."""
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return pd.read_csv(io.BytesIO(raw), **kw)


_PACE_LAST = {}


def http_get(url, kind, ttl=None, headers=None, timeout=30, pace=0.0, cache=True, attempts=3):
    """Cached + retried GET -> response bytes (the shared transport for the keyless sources).

    Browser User-Agent by default; `headers` are added on top (e.g. Authorization). A 4xx other
    than 429 raises ValueError: deterministic, so it is neither retried nor cached. `pace` is the
    minimum gap in seconds between live calls of the same `kind` in this process (Companies House,
    GDELT). `cache=False` skips the file cache entirely, even when IC_CACHE_TTL is set: use it when
    the caller must inspect the body before deciding it is cacheable (GDELT's rate-limit text).
    The cache key is the URL alone, never the headers, so no credential lands in a cache name."""
    def _fetch():
        if pace:
            last = _PACE_LAST.get(kind)
            if last is not None:
                wait = pace - (time.time() - last)
                if wait > 0:
                    time.sleep(wait)
        h = {"User-Agent": _UA}
        h.update(headers or {})
        req = urllib.request.Request(url, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise ValueError(f"HTTP {e.code} for {url.split('?')[0]}") from e
            raise
        finally:
            if pace:
                _PACE_LAST[kind] = time.time()

    def _live():
        return _retry(_fetch, attempts=attempts, no_retry=(ValueError,))
    return _cached(kind, url, _live, ttl=ttl) if cache else _live()


def http_json(url, kind, ttl=None, **kw):
    """http_get + json.loads. A body that is not JSON raises ValueError."""
    raw = http_get(url, kind, ttl=ttl, **kw)
    try:
        return json.loads(raw)
    except ValueError as e:
        raise ValueError(f"non-JSON response from {url.split('?')[0]}: {raw[:120]!r}") from e


def load_config_json(name):
    """config/<name> as a dict; {} when missing or unreadable."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", name)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


_NAME_STOP = {"plc", "group", "holdings", "holding", "limited", "ltd", "the", "and", "co", "company",
              "inc", "corp", "corporation", "sa", "nv", "se", "ag", "investments", "trust"}


def norm_company(name):
    """Company name -> comparable token tuple: lower-case, punctuation to spaces, legal-form and
    filler words dropped. 'Rolls-Royce Holdings plc' -> ('rolls', 'royce'); 'GSK PLC' -> ('gsk',)."""
    import re
    toks = re.sub(r"[^a-z0-9]+", " ", str(name or "").lower().replace("&", " and ")).split()
    kept = tuple(t for t in toks if t not in _NAME_STOP)
    return kept or tuple(toks)


def yahoo_name(ticker):
    """Yahoo longName/shortName for a ticker, or None (never raises)."""
    try:
        import yfinance as yf
        i = yf.Ticker(ticker).info or {}
        return i.get("longName") or i.get("shortName")
    except Exception:
        return None


def safe(fn, label, errs):
    """Run fn(), returning its value or None; on exception append '<label>: <err>' to errs.
    The shared graceful-degradation idiom (promoted from fx_data._safe) so one fragile
    fetch/compute can never abort a macro pack build."""
    try:
        return fn()
    except Exception as e:
        errs.append(f"{label}: {e}")
        return None


def _vendor_get(url_env, key_env, ticker):
    """Generic premium-feed adapter: GET <url>?ticker=<t> as JSON if <url_env> is set, else None.
    The single graceful-degradation seam for paid data — callers get None until a feed is wired."""
    url = os.environ.get(url_env)
    if not url:
        return None
    key = os.environ.get(key_env) if key_env else None
    headers = {"User-Agent": _UA}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        sep = "&" if "?" in url else "?"
        req = urllib.request.Request(f"{url}{sep}ticker={ticker}", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except Exception:
        return None

def borrow_data(ticker):
    """Securities-lending adapter (fee_bps, utilization, on_loan, fee_vol). PREMIUM: S3 / S&P Global
    Securities Finance / DataLend / Ortex / IBKR. Set BORROW_FEED_URL (+optional BORROW_FEED_KEY)."""
    return _vendor_get("BORROW_FEED_URL", "BORROW_FEED_KEY", ticker)

def flow_data(ticker):
    """Fund-flow / forced-seller adapter (mutual-fund flow-induced trading, index-reconstitution
    calendar, MFFlow). PREMIUM. Set FLOW_FEED_URL (+optional FLOW_FEED_KEY)."""
    return _vendor_get("FLOW_FEED_URL", "FLOW_FEED_KEY", ticker)

def attention_data(ticker):
    """Retail attention / social-sentiment adapter (Google SVI, StockTwits/Twitter sentiment &
    disagreement). PREMIUM/rate-limited. Set ATTENTION_FEED_URL (+optional ATTENTION_FEED_KEY)."""
    return _vendor_get("ATTENTION_FEED_URL", "ATTENTION_FEED_KEY", ticker)

def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))

def _norm_pdf(x):
    return math.exp(-0.5 * float(x) * float(x)) / math.sqrt(2.0 * math.pi)

def zscore_last(series, lookback=None):
    """z-score of the most recent observation vs a trailing window (full series if None)."""
    s = pd.Series(series).dropna()
    if lookback:
        s = s.tail(lookback)
    if len(s) < 5 or float(s.std()) == 0.0:
        return None
    return float((s.iloc[-1] - s.mean()) / s.std())

def probit_fit(y, X, iters=100):
    """Fisher-scoring probit (numpy-only; the repo avoids statsmodels/scipy). y in {0,1};
    X is (n,) or (n,k) WITHOUT an intercept (one is prepended). Returns [b0, b1, ...]."""
    y = np.asarray(y, float)
    X = np.asarray(X, float)
    if X.ndim == 1:
        X = X.reshape(-1, 1)
    n = len(y)
    Xd = np.column_stack([np.ones(n), X])
    k = Xd.shape[1]
    beta = np.zeros(k)
    eps = 1e-6
    for _ in range(iters):
        eta = Xd @ beta
        p = np.clip(np.array([_norm_cdf(v) for v in eta]), eps, 1 - eps)
        phi = np.array([_norm_pdf(v) for v in eta])
        w = phi ** 2 / (p * (1 - p))
        g = Xd.T @ (phi * (y - p) / (p * (1 - p)))
        H = Xd.T @ (Xd * w[:, None])
        try:
            step = np.linalg.solve(H + 1e-8 * np.eye(k), g)
        except np.linalg.LinAlgError:
            break
        beta = beta + step
        if np.max(np.abs(step)) < 1e-8:
            break
    return beta

def quantile_reg(y, X, tau=0.5, iters=200):
    """IRLS quantile regression (numpy-only). y (n,), X (n,) or (n,k) WITHOUT intercept.
    Returns [b0, b1, ...] for the tau-th conditional quantile (used for Growth-at-Risk)."""
    y = np.asarray(y, float)
    X = np.asarray(X, float)
    if X.ndim == 1:
        X = X.reshape(-1, 1)
    n = len(y)
    Xd = np.column_stack([np.ones(n), X])
    k = Xd.shape[1]
    beta = np.linalg.lstsq(Xd, y, rcond=None)[0]
    eps = 1e-6
    for _ in range(iters):
        r = y - Xd @ beta
        w = np.where(r >= 0, tau, 1 - tau) / np.maximum(np.abs(r), eps)
        WX = Xd * w[:, None]
        try:
            beta_new = np.linalg.solve(Xd.T @ WX + 1e-8 * np.eye(k), Xd.T @ (w * y))
        except np.linalg.LinAlgError:
            break
        if np.max(np.abs(beta_new - beta)) < 1e-8:
            beta = beta_new
            break
        beta = beta_new
    return beta
