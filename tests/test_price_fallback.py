"""Offline tests for the price-history fallback chain in common.yf_history, the IBKR staging tool
(tools/ibkr_prices.py) and the optional OpenBB bridge. Fixtures are synthetic, except Yahoo chart answers
saved as served under tests/fixtures/yahoo_chart: no broker data is committed, and nothing touches the
network or the broker."""
import copy
import json
import os
import pickle
import sys
import tempfile
import types
import urllib.error
import urllib.parse

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

_TMP = tempfile.mkdtemp(prefix="ic-cache-test-")
os.environ["IC_CACHE_DIR"] = _TMP
os.environ["IC_CACHE_TTL"] = "0"

import common  # noqa: E402
import ibkr_prices  # noqa: E402
import openbb_bridge  # noqa: E402

FAILURES = []
YAHOO_CHART = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "yahoo_chart")


def check(name, cond, detail=""):
    print(f"{'ok' if cond else 'FAIL':4s}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def _frame(n=5, end="2026-11-24", px=100.0):
    idx = pd.bdate_range(end=end, periods=n)
    return pd.DataFrame({"Open": px, "High": px, "Low": px, "Close": px, "Volume": 1.0}, index=idx)


class Patch:
    """Swap module attributes for the duration of a with-block."""
    def __init__(self, mod, **kw):
        self.mod, self.kw, self.old = mod, kw, {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = getattr(self.mod, k)
            setattr(self.mod, k, v)

    def __exit__(self, *exc):
        for k, v in self.old.items():
            setattr(self.mod, k, v)


def _raise(e):
    def f(*a, **k):
        raise e
    return f


NO_RETRY = dict(_retry=lambda fetch, **k: fetch())


def _synthetic_response(start="2026-11-16", n=8, close0=20.0, div=None):
    days = pd.bdate_range(start=start, periods=n)
    closes = [close0 + 0.1 * i for i in range(n)]
    js = {"chart_step": 86400, "delayed": 900, "source": "Last",
          "time": [d.strftime("%Y-%m-%dT08:00:00Z") for d in days],
          "open": closes, "high": [c + 0.2 for c in closes], "low": [c - 0.2 for c in closes],
          "close": closes, "volume": [1000 + i for i in range(n)]}
    if div:
        js["corp_actions"] = [{"type": "CashDividends", "date": div[0], "value": str(div[1]), "currency": "GBP"}]
    return js


def test_leg_order_and_provenance():
    yf_df = _frame()
    with Patch(common, _yf_leg=lambda *a: yf_df, _yahoo_chart_fallback=_raise(AssertionError("not reached")), **NO_RETRY):
        df = common.yf_history("AAA")
    check("chain: yfinance serves first", df.attrs.get("price_source") == "yfinance")
    with Patch(common, _yf_leg=lambda *a: pd.DataFrame(), _yahoo_chart_fallback=lambda *a: _frame(), **NO_RETRY):
        df = common.yf_history("AAA")
    check("chain: chart fallback labelled", df.attrs.get("price_source") == "yahoo_chart")
    ob = _frame()
    ob.attrs["price_source"] = "openbb:nasdaq"
    with Patch(common, _yf_leg=lambda *a: None, _yahoo_chart_fallback=_raise(ValueError("No price data")),
               _ibkr_staged=lambda *a: None, _openbb_leg=lambda *a: ob, **NO_RETRY):
        df = common.yf_history("AAA")
    check("chain: openbb leg keeps its provider label", df.attrs.get("price_source") == "openbb:nasdaq")


def test_retry_semantics():
    seen = {"retry": 0}

    def counting_retry(fetch, **k):
        seen["retry"] += 1
        return fetch()
    with Patch(common, _yf_leg=lambda *a: None, _yahoo_chart_fallback=_raise(urllib.error.URLError("dns")),
               _ibkr_staged=lambda *a: None, _openbb_leg=lambda *a: None, _retry=counting_retry):
        try:
            common.yf_history("NETFAIL")
            check("chain: network error re-raised", False)
        except urllib.error.URLError:
            check("chain: network error re-raised (so _retry retries)", True)
        except ValueError as e:
            check("chain: network error re-raised (so _retry retries)", False, str(e))
    with Patch(common, _yf_leg=lambda *a: None, _yahoo_chart_fallback=_raise(ValueError("No price data")),
               _ibkr_staged=lambda *a: None, _openbb_leg=lambda *a: None, **NO_RETRY):
        try:
            common.yf_history("NODATA.L", "6mo")
            check("chain: all-empty -> ValueError", False)
        except ValueError as e:
            check("chain: all-empty -> ValueError naming every leg and the staging hint",
                  all(x in str(e) for x in ("yfinance", "yahoo_chart", "ibkr_staged", "openbb", "ibkr_prices.py need")), str(e))
    with open(os.path.join(common.ibkr_prices_dir(), "_needed.json"), encoding="utf-8") as fh:
        needed = json.load(fh)
    check("chain: unpriced symbol recorded for `need`", "NODATA.L" in needed and "6mo" in needed["NODATA.L"]["periods"])
    check("chain: a network failure is recorded too", "NETFAIL" in needed)


def test_fx_and_futures_skip_fallback_legs():
    check("fallback legs skip =X", common._ibkr_staged("JPY=X") is None and common._openbb_leg("JPY=X") is None)
    check("fallback legs skip =F and deferred codes", common._no_price_fallback("CL=F") and common._no_price_fallback("GCZ26.CMX"))
    check("equities are eligible", not common._no_price_fallback("GSK.L") and not common._no_price_fallback("NVDA"))
    try:
        ibkr_prices.ingest("EURUSD=X", _synthetic_response())
        check("ingest refuses FX", False)
    except ValueError:
        check("ingest refuses FX", True)


def test_attrs_survive_cache_and_dedupe():
    df = _frame()
    df.attrs["price_source"] = "ibkr_staged"
    check("attrs survive pickle (the yf cache)", pickle.loads(pickle.dumps(df)).attrs.get("price_source") == "ibkr_staged")
    dup = pd.concat([df, df.tail(1)])
    dup.attrs["price_source"] = "ibkr_staged"
    with Patch(common, _cached=lambda *a, **k: dup):
        out = common.yf_history("DUP")
    check("attrs survive the duplicate-bar cleanup", out.attrs.get("price_source") == "ibkr_staged"
          and not out.index.has_duplicates)


def test_ingest_units_dividends_and_serve():
    today = pd.Timestamp.today().normalize()
    start = (today - pd.tseries.offsets.BDay(7)).strftime("%Y-%m-%d")
    ex = (today - pd.tseries.offsets.BDay(3)).strftime("%Y%m%d")
    js = _synthetic_response(start=start, n=8, close0=20.0, div=(ex, 0.5))
    try:
        ibkr_prices.ingest("TEST.L", js)
        check("ingest: .L without units refused", False)
    except ValueError as e:
        check("ingest: .L without units refused", "--yahoo-units" in str(e))
    r = ibkr_prices.ingest("TEST.L", js, contract_id=1, yahoo_units="GBp")
    check("ingest: pounds scaled to pence", r["units_scale"] == 100.0 and abs(r["last_close_yahoo_units"] - 2070.0) < 1e-6,
          str(r["last_close_yahoo_units"]))
    check("ingest: one dividend applied", r["dividends_applied"] == 1)
    with open(common.ibkr_prices_file("TEST.L"), encoding="utf-8") as fh:
        rec = json.load(fh)
    exd = pd.Timestamp(ex).strftime("%Y-%m-%d")
    pre = [b for b in rec["bars"] if b["date"] < exd]
    post = [b for b in rec["bars"] if b["date"] >= exd]
    prev_close = pre[-1]["close"] / 100.0
    f = rec["dividends_applied"][0]["factor"]
    check("ingest: factor = 1 - div/prev_close", abs(f - (1 - 0.5 / (prev_close / f))) < 1e-4, f"{f}")
    check("ingest: bars on/after ex-date untouched", abs(post[0]["close"] - 100.0 * float(js["close"][len(pre)])) < 1e-6)
    by_ref = ibkr_prices.choose_scale("TEST.L", 20.7, ref_price="2069")
    check("ingest: --ref-price picks x100", by_ref == 100.0)
    check("ingest: GBP-quoted .L line stays x1", ibkr_prices.choose_scale("SGLN.L", 50.0, yahoo_units="GBP") == 1.0)
    with Patch(common, _yf_leg=lambda *a: None, _yahoo_chart_fallback=_raise(ValueError("No price data")),
               _openbb_leg=lambda *a: None, **NO_RETRY):
        df = common.yf_history("TEST.L", "1mo")
    check("chain: staged IBKR bars serve when Yahoo fails", df.attrs.get("price_source") == "ibkr_staged"
          and list(df.columns) == ["Open", "High", "Low", "Close", "Volume"] and len(df) == 8, str(df.attrs))
    n = ibkr_prices.need()
    check("need: staged symbol no longer listed", all(x["symbol"] != "TEST.L" for x in n["needed"]))


def test_stale_staged_rejected():
    old = _synthetic_response(start="2026-01-05", n=5)
    ibkr_prices.ingest("STALE", old)
    try:
        common._ibkr_staged("STALE", "1y")
        check("staged: stale file refused", False)
    except ValueError as e:
        check("staged: stale file refused", "days old" in str(e), str(e))


def test_parse_variants_and_session_dates():
    df, _ = ibkr_prices.parse_response({"bars": [{"t": "2026-11-24T14:30:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10}]}, "AAA")
    check("parse: bar-list variant", df["Close"].iloc[0] == 1.5 and df.index[0] == pd.Timestamp("2026-11-24"))
    asx, _ = ibkr_prices.parse_response({"time": ["2026-11-24T23:00:00Z"], "open": [1], "high": [1], "low": [1],
                                         "close": [1], "volume": [1]}, "BHP.AX")
    check("parse: ASX open (prior UTC day) maps to the local session date", asx.index[0] == pd.Timestamp("2026-11-25"))
    c = ibkr_prices.connector_calls("GSK.L")
    check("need: LSE hint + corporate actions requested", c["1_search_contracts"]["query"] == "GSK"
          and c["2_get_price_history"]["exchange"] == "LSE" and c["2_get_price_history"]["include_corporate_actions"])
    check("need: IBKR_YAHOO inverted", ibkr_prices.ibkr_symbol("RR.L") == "RR")


def test_openbb_bridge():
    with Patch(openbb_bridge, available=lambda: False):
        check("bridge absent: price leg returns None", openbb_bridge.price_history("NVDA") is None)
        check("bridge absent: status names the install file", "requirements-openbb.txt" in openbb_bridge.short_interest("NVDA")["status"])
    calls = []

    class Res:
        def __init__(self, df):
            self.df = df

        def to_df(self):
            return self.df

    def hist(sym, provider, start_date):
        calls.append((sym, provider))
        if provider == "nasdaq":
            raise RuntimeError("blocked")
        idx = pd.date_range("2026-11-17", periods=5, freq="B")
        return Res(pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 2.0, "volume": 3.0}, index=idx))
    fake = type("O", (), {})()
    fake.equity = type("E", (), {})()
    fake.equity.price = type("P", (), {"historical": staticmethod(hist)})()
    with Patch(openbb_bridge, available=lambda: True, _OBB=fake):
        df = openbb_bridge.price_history("BRK-B", "1mo", today="2026-11-24")
        check("bridge: nasdaq then cboe for US", calls == [("BRK.B", "nasdaq"), ("BRK-B", "cboe")], str(calls))
        check("bridge: Yahoo-shaped + labelled", df is not None and list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
              and df.attrs["price_source"] == "openbb:cboe" and "splits only" in df.attrs["adjusted"])
        calls.clear()
        openbb_bridge.price_history("RY.TO", "1mo", today="2026-11-24")
        check("bridge: tmx only for Canadian listings", calls == [("RY", "tmx")], str(calls))
        check("bridge: no route for .L, ^ or =X", all(openbb_bridge.price_history(s) is None for s in ("GSK.L", "^VIX", "JPY=X")))
        os.environ["IC_OPENBB_PRICE_LEG"] = "0"
        try:
            check("bridge: IC_OPENBB_PRICE_LEG=0 disables the leg", openbb_bridge.price_history("NVDA") is None)
        finally:
            os.environ.pop("IC_OPENBB_PRICE_LEG", None)


# --- London dividend adjustment (Yahoo applies pence dividends at 1/100 on GBp lines) ---------
_LDN_IDX = pd.bdate_range("2026-11-02", periods=10)
_LDN_CLOSE = [1000.0, 1010.0, 1020.0, 1030.0, 1040.0, 990.0, 1000.0, 1005.0, 1000.0, 1010.0]
_LDN_DIVS = pd.Series([52.0, 10.0], index=[_LDN_IDX[5], _LDN_IDX[8]])  # pence, like the price


def _ldn_raw():
    c = pd.Series(_LDN_CLOSE, index=_LDN_IDX)
    return pd.DataFrame({"Open": c - 2, "High": c + 5, "Low": c - 5, "Close": c, "Volume": 1e6,
                         "Dividends": _LDN_DIVS.reindex(_LDN_IDX).fillna(0.0), "Stock Splits": 0.0})


def _ldn_factor(scale=1.0):
    """Expected factor per bar; scale=100 reproduces Yahoo's broken pence-as-pounds factor."""
    f1 = 1 - 52.0 / scale / 1040.0   # first ex-date: prior close 1040
    f2 = 1 - 10.0 / scale / 1005.0   # second ex-date: prior close 1005
    return pd.Series([f1 * f2] * 5 + [f2] * 3 + [1.0] * 2, index=_LDN_IDX)


def _near(a, b, tol=1e-12):
    return bool(((pd.Series(a) - pd.Series(b)).abs() <= tol * pd.Series(b).abs().clip(lower=1)).all())


def test_dividend_adjust_ohlc():
    raw = _ldn_raw()
    out = common.dividend_adjust_ohlc(raw, _LDN_DIVS)
    f = _ldn_factor()
    check("div adjust: Close scaled by prod(1 - D/prior close) over later ex-dates",
          _near(out["Close"], raw["Close"] * f), str((out["Close"] / raw["Close"]).round(6).tolist()))
    check("div adjust: Open/High/Low carry the same factor",
          all(_near(out[c], raw[c] * f) for c in ("Open", "High", "Low")))
    check("div adjust: Volume, Dividends, Stock Splits untouched",
          all(out[c].equals(raw[c]) for c in ("Volume", "Dividends", "Stock Splits")))
    r = out["Close"].iloc[5] / out["Close"].iloc[4] - 1
    check("div adjust: return across the ex-date is close / (prior close - dividend) - 1 (multiplicative back-adjust)",
          abs(r - (990.0 / (1040.0 - 52.0) - 1)) < 1e-12, f"{r:.6f}")
    r_bad = (990.0 * 1.0) / (1040.0 * (1 - 0.52 / 1040.0)) - 1
    check("div adjust: ...which the pence-as-pounds factor would miss (price-only, about -4.8%)",
          r > 0 > r_bad, f"rebuilt {r:+.4%} vs 1/100 factor {r_bad:+.4%}")
    check("div adjust: input frame not mutated", raw["Close"].tolist() == _LDN_CLOSE)
    check("div adjust: None / empty dividends leave the frame unchanged",
          common.dividend_adjust_ohlc(raw, None).equals(raw)
          and common.dividend_adjust_ohlc(raw, pd.Series(dtype=float)).equals(raw))
    odd = pd.Series([5.0, 2000.0, float("nan")], index=[pd.Timestamp("2026-10-01"), _LDN_IDX[3], _LDN_IDX[6]])
    check("div adjust: an ex-date before the first bar, D >= prior close, or NaN is skipped",
          common.dividend_adjust_ohlc(raw, odd).equals(raw))


class _FakeYF:
    """Stands in for the yfinance module: Ticker(t).history(...) serves synthetic frames."""
    def __init__(self, raw, yahoo_adj):
        self.raw, self.yahoo_adj, self.calls = raw, yahoo_adj, []

    def Ticker(self, t):
        fake = self

        class T:
            def history(self, period, interval, auto_adjust):
                fake.calls.append((t, interval, auto_adjust))
                if auto_adjust:
                    return fake.yahoo_adj
                return fake.raw
        return T()


def _yahoo_frames():
    raw = _ldn_raw()
    bad = _ldn_factor(scale=100.0)  # what Yahoo ships for a GBp line
    raw.insert(4, "Adj Close", raw["Close"] * bad)
    yahoo_adj = raw.drop(columns=["Adj Close"]).copy()
    for c in ("Open", "High", "Low", "Close"):
        yahoo_adj[c] = yahoo_adj[c] * bad
    return raw, yahoo_adj


def test_yf_leg_rebuilds_london_only():
    raw, yahoo_adj = _yahoo_frames()
    fake = _FakeYF(raw, yahoo_adj)
    saved = sys.modules.get("yfinance")
    sys.modules["yfinance"] = fake
    try:
        ldn = common._yf_leg("SYN.L", "5y", "1d")
        check("yf leg: .L daily fetched unadjusted", fake.calls[-1] == ("SYN.L", "1d", False), str(fake.calls))
        check("yf leg: .L Close carries the full pence dividend factor",
              _near(ldn["Close"], raw["Close"] * _ldn_factor()))
        check("yf leg: .L frame has auto_adjust=True's columns", list(ldn.columns) == list(yahoo_adj.columns),
              str(list(ldn.columns)))
        us = common._yf_leg("SYN", "5y", "1d")
        check("yf leg: non-London served exactly as Yahoo auto-adjusts it",
              us is yahoo_adj and fake.calls[-1] == ("SYN", "1d", True))
        wk = common._yf_leg("SYN.L", "5y", "1wk")
        check("yf leg: non-daily .L bars keep Yahoo's path", wk is yahoo_adj and fake.calls[-1][2] is True)
    finally:
        if saved is None:
            sys.modules.pop("yfinance", None)
        else:
            sys.modules["yfinance"] = saved


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def _chart_payload():
    ts = [int(d.tz_localize("Europe/London").tz_convert("UTC").timestamp()) + 8 * 3600 for d in _LDN_IDX]
    c = _LDN_CLOSE
    bad = _ldn_factor(scale=100.0)
    divs = {str(ts[i]): {"amount": a, "date": ts[i]} for i, a in ((5, 52.0), (8, 10.0))}
    return {"chart": {"result": [{
        "meta": {"currency": "GBp", "exchangeTimezoneName": "Europe/London"}, "timestamp": ts,
        "events": {"dividends": divs},
        "indicators": {"quote": [{"open": [x - 2 for x in c], "high": [x + 5 for x in c], "low": [x - 5 for x in c],
                                  "close": c, "volume": [1e6] * len(c)}],
                       "adjclose": [{"adjclose": [x * b for x, b in zip(c, bad)]}]}}]}}


def test_chart_leg_rebuilds_london_only():
    payload = _chart_payload()
    with Patch(common.urllib.request, urlopen=lambda req, timeout=30: _Resp(payload)):
        ldn = common._yahoo_chart_fallback("SYN.L", "5y", "1d")
        us = common._yahoo_chart_fallback("SYN", "5y", "1d")
    check("chart leg: .L rebuilt from the pence dividend events",
          _near(ldn["Close"], pd.Series(_LDN_CLOSE, index=_LDN_IDX) * _ldn_factor()),
          str((ldn["Close"] / pd.Series(_LDN_CLOSE, index=_LDN_IDX)).round(6).tolist()))
    check("chart leg: .L session dates line up with the dividend dates", list(ldn.index) == list(_LDN_IDX))
    adj = payload["chart"]["result"][0]["indicators"]["adjclose"][0]["adjclose"]
    check("chart leg: non-London keeps Yahoo's adjclose", us["Close"].tolist() == adj)


def _shimmed(ticker_cls):
    """common's yfinance shim installed on a stand-in Ticker class, which it returns patched."""
    fake = types.ModuleType("yfinance")
    fake.Ticker = ticker_cls
    saved = sys.modules.get("yfinance")
    sys.modules["yfinance"] = fake
    try:
        common._install_yahoo_urllib_shim()
    finally:
        if saved is None:
            sys.modules.pop("yfinance", None)
        else:
            sys.modules["yfinance"] = saved
    return fake.Ticker


def _yahoo_answering(payload):
    """urlopen standing in for Yahoo's chart endpoint over a saved answer: a period1/period2 request
    gets the bars stamped in [period1, period2), a range request all of them."""
    def urlopen(req, timeout=30):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        res = copy.deepcopy(payload["chart"]["result"][0])
        if "period1" in q:
            p1, p2 = int(q["period1"][0]), int(q["period2"][0])
            keep = [p1 <= t < p2 for t in res["timestamp"]]
            res["timestamp"] = [t for t, k in zip(res["timestamp"], keep) if k]
            for block in res["indicators"]["quote"] + res["indicators"].get("adjclose", []):
                for key, vals in block.items():
                    block[key] = [v for v, k in zip(vals, keep) if k]
        return _Resp({"chart": {"result": [res]}})
    return urlopen


def test_history_shim_passes_start_and_end_through():
    """Bug fixed: the shim sent a period of its own beside the caller's start and end. yfinance raises on all
    three and reads a period beside one bound as the window's length, so a dated request came back as one month."""
    class Ticker:
        calls = []

        def __init__(self, ticker):
            self.ticker = ticker

        def history(self, *a, **k):
            Ticker.calls.append((a, k))
            return _frame()

    _shimmed(Ticker)("NVDA").history(start="2024-06-03", end="2024-06-15", auto_adjust=False, actions=True)
    check("shim: start and end reach yfinance with no period of the shim's own",
          Ticker.calls[-1] == ((), {"start": "2024-06-03", "end": "2024-06-15", "auto_adjust": False, "actions": True}),
          str(Ticker.calls[-1]))


def test_history_shim_fallback_serves_the_dated_window():
    """Same bug, on the path taken when yfinance's own transport fails: the chart fallback served one month whatever
    start and end said. AIR.NZ's sessions open before UTC midnight, so the fallback must ask from before the start
    date and cut by session date: start included, end excluded, as yfinance reads them."""
    class Ticker:
        def __init__(self, ticker):
            self.ticker = ticker

        def history(self, *a, **k):
            raise ConnectionResetError("TLS reset by the egress proxy")

    with open(os.path.join(YAHOO_CHART, "AIR.NZ_2024-06_1d.json"), encoding="utf-8") as fh:
        payload = json.load(fh)
    shimmed = _shimmed(Ticker)
    with Patch(common.urllib.request, urlopen=_yahoo_answering(payload)):
        dated = shimmed("AIR.NZ").history(start="2024-06-04", end="2024-06-07")
        from_start = shimmed("AIR.NZ").history(start="2024-06-05")
    check("shim fallback: start 4 June, end 7 June serve the 4, 5 and 6 June sessions",
          list(dated.index) == list(pd.to_datetime(["2024-06-04", "2024-06-05", "2024-06-06"])), str(list(dated.index)))
    check("shim fallback: start alone serves every session from it",
          list(from_start.index) == list(pd.to_datetime(["2024-06-05", "2024-06-06", "2024-06-07"])),
          str(list(from_start.index)))


class _YfinanceDown:
    """For a with-block, yfinance as tools import it is one whose own history transport fails, with common's shim
    installed, so every Ticker.history call is served by the chart fallback."""
    def __enter__(self):
        class Ticker:
            def __init__(self, ticker):
                self.ticker = ticker

            def history(self, *a, **k):
                raise ConnectionResetError("TLS reset by the egress proxy")

        fake = types.ModuleType("yfinance")
        fake.Ticker = _shimmed(Ticker)
        self.saved = sys.modules.get("yfinance")
        sys.modules["yfinance"] = fake

    def __exit__(self, *exc):
        if self.saved is None:
            sys.modules.pop("yfinance", None)
        else:
            sys.modules["yfinance"] = self.saved


def _saved_chart(name):
    with open(os.path.join(YAHOO_CHART, name), encoding="utf-8") as fh:
        return json.load(fh)


def _attempt(fn):
    """fn's result, or the exception it raised, so a check can report it."""
    try:
        return fn()
    except Exception as e:
        return e


def test_history_shim_fallback_keeps_splits_and_raw_closes():
    """Bug fixed: the chart fallback behind the shim ignored auto_adjust=False and actions, so with yfinance's
    transport down it served dividend-adjusted prices and no Dividends or Stock Splits columns. The decision ledger
    then read no split history, and screen_backtest's fetch_raw_default raised on the missing column. NVDA's answer
    for 3 to 14 June 2024 carries its 10-for-1 split on 10 June and a 0.01 dividend on 11 June."""
    import decision_ledger
    import screen_backtest
    payload = _saved_chart("NVDA_2024-06_1d.json")
    closes = payload["chart"]["result"][0]["indicators"]["quote"][0]["close"]
    with _YfinanceDown(), Patch(common.urllib.request, urlopen=_yahoo_answering(payload)), Patch(common, **NO_RETRY):
        splits = _attempt(lambda: decision_ledger.fetch_splits_default("NVDA", "2024-06-03"))
        raw = _attempt(lambda: screen_backtest.fetch_raw_default("NVDA", 1))
    check("shim fallback: the decision ledger reads NVDA's 10-for-1 split", splits == [("2024-06-10", 10.0)], repr(splits))
    ok = isinstance(raw, pd.DataFrame)
    check("shim fallback: fetch_raw_default gets Yahoo's closes, not the dividend-adjusted ones",
          ok and raw["Close"].tolist() == closes, repr(raw) if not ok else str(raw["Close"].tolist()))
    check("shim fallback: fetch_raw_default gets the split on 10 June and no other",
          ok and raw["Stock Splits"][raw["Stock Splits"] != 0].to_dict() == {pd.Timestamp("2024-06-10"): 10.0},
          "" if not ok else str(raw["Stock Splits"].to_dict()))


def test_london_leg_on_the_shim_fallback_adjusts_once():
    """Same bug, on the London yfinance leg: it asks for auto_adjust=False bars and rebuilds the dividend factor from
    their Dividends column, so the fallback serving that call must hand over Yahoo's own closes and the dividends,
    or the bars come back adjusted twice or not at all. VOD.L went ex-dividend 3.7899p on 6 June 2024."""
    payload = _saved_chart("VOD.L_2024-06_1d.json")
    closes = payload["chart"]["result"][0]["indicators"]["quote"][0]["close"]
    with _YfinanceDown(), Patch(common.urllib.request, urlopen=_yahoo_answering(payload)):
        raw = sys.modules["yfinance"].Ticker("VOD.L").history(period="1mo", auto_adjust=False)
        leg = common._yf_leg("VOD.L", "1mo", "1d")
    ok = not raw.empty and "Dividends" in raw.columns
    check("shim fallback: London auto_adjust=False gets Yahoo's closes and the 6 June dividend",
          ok and raw["Close"].tolist() == closes
          and raw["Dividends"][raw["Dividends"] != 0].round(4).to_dict() == {pd.Timestamp("2024-06-06"): 3.7899},
          str(raw.columns.tolist()))
    factor = 1 - 3.7898998 / closes[2]  # the 5 June close, the last before the ex-date
    check("London leg on the fallback: closes before 6 June scaled once by the dividend, later ones as Yahoo sent them",
          _near(leg["Close"].tolist(), [c * factor for c in closes[:3]] + closes[3:]), str(leg["Close"].tolist()))


def test_london_cache_key_versioned():
    stale, fresh = _frame(px=1.0), _frame(px=2.0)
    os.environ["IC_CACHE_TTL"] = "3600"
    try:
        common._cached("yf", "OLD.L|2y|1d", lambda: stale)   # a pre-fix London frame
        common._cached("yf", "OLD|2y|1d", lambda: stale)     # a non-London frame
        with Patch(common, _yf_leg=lambda *a: fresh, **NO_RETRY):
            ldn = common.yf_history("OLD.L")
            us = common.yf_history("OLD")
        check("cache: a pre-fix London frame is not served", float(ldn["Close"].iloc[-1]) == 2.0)
        check("cache: non-London cache key unchanged", float(us["Close"].iloc[-1]) == 1.0)
    finally:
        os.environ["IC_CACHE_TTL"] = "0"



def test_repair_pence_flips():
    idx = pd.bdate_range(end="2026-11-24", periods=6)
    px = [61.0, 0.61, 61.0, 0.605, 0.605, 60.5]
    df = pd.DataFrame({"Open": px, "High": px, "Low": px, "Close": px, "Volume": 1.0}, index=idx)
    out = common.repair_pence_flips(df)
    check("pence flips are rescaled", out["Close"].round(2).tolist() == [61.0, 61.0, 61.0, 60.5, 60.5, 60.5])
    crash = df.assign(Close=[61.0, 60.0, 0.5, 0.5, 0.6, 0.6])
    check("a one-way collapse is left alone", common.repair_pence_flips(crash).equals(crash))


def _ohlc(rows):
    """{date: (open, high, low, close)} -> a Yahoo-shaped daily frame."""
    idx = pd.to_datetime(list(rows))
    o, h, lo, c = zip(*rows.values())
    return pd.DataFrame({"Open": o, "High": h, "Low": lo, "Close": c, "Volume": 0}, index=idx)


def test_fx_pair_close_on_its_session():
    """Yahoo's daily JPY=X row carries the print from the start of its own day, so USD/JPY's close after the
    2026-07-31 session sat on the 08-03 row, and the watcher and the scorecard read a level reached that day as
    unfilled. Rows are Yahoo's, served by yfinance on 2026-12-31, the December ones at about 13:00 London with
    the 12-31 bar still trading."""
    summer = _ohlc({"2026-07-29": (163.858002, 163.882996, 163.292999, 163.863998),
                    "2026-07-30": (163.253006, 163.733002, 157.994003, 163.300003),
                    "2026-07-31": (160.179001, 160.835999, 158.667999, 160.182999),
                    "2026-08-03": (157.697998, 157.869003, 155.255997, 157.582001),
                    "2026-08-04": (157.539001, 157.951996, 157.231003, 157.529007)})
    with Patch(common, _yf_leg=lambda *a: summer.copy(), **NO_RETRY):
        out = common.yf_history("JPY=X", "1y")
    check("FX: the close after the 2026-07-31 session is on the 07-31 row, 157.582",
          out.loc["2026-07-31", "Close"] == 157.582001 and out.loc["2026-07-30", "Close"] == 160.182999,
          str(out["Close"].tolist()))
    check("FX: Open stays, High and Low take in the moved close", out.loc["2026-07-31", "Open"] == 160.179001
          and out.loc["2026-07-31", "Low"] == 157.582001 and out.loc["2026-07-31", "High"] == 160.835999
          and bool(((out["Low"] <= out["Close"]) & (out["Close"] <= out["High"])).all()), str(out.loc["2026-07-31"].tolist()))

    december = _ohlc({"2026-12-29": (162.606003, 162.820007, 162.552002, 162.582993),
                      "2026-12-30": (162.729996, 162.785004, 162.119003, 162.735992),
                      "2026-12-31": (162.380005, 162.574005, 162.210999, 162.563004)})
    with Patch(common, _yf_leg=lambda *a: december.copy(), **NO_RETRY):
        out = common.yf_history("JPY=X", "1mo")
    check("FX: the row before a still-trading day closes at that day's open; the newest keeps the latest print",
          out["Close"].tolist() == [162.735992, 162.380005, 162.563004], str(out["Close"].tolist()))

    fxy = _ohlc({"2026-07-30": (56.369999, 58.029999, 56.349998, 57.580002),
                 "2026-07-31": (57.520000, 58.009998, 57.380001, 57.660000),
                 "2026-08-03": (58.619999, 58.720001, 58.430000, 58.500000)})
    hourly = _ohlc({"2026-12-31 11:00": (162.485992, 162.535004, 162.477005, 162.524002),
                    "2026-12-31 12:00": (162.513000, 162.574005, 162.513000, 162.557007),
                    "2026-12-31 13:00": (162.559998, 162.615997, 162.552994, 162.580002)})
    with Patch(common, _yf_leg=lambda *a: fxy.copy(), **NO_RETRY):
        eq = common.yf_history("FXY", "1y")
    with Patch(common, _yf_leg=lambda *a: hourly.copy(), **NO_RETRY):
        hr = common.yf_history("JPY=X", "5d", interval="1h")
    check("an ETF's daily bars and FX hourly bars come back as served",
          eq[fxy.columns].equals(fxy) and hr[hourly.columns].equals(hourly))


if __name__ == "__main__":
    test_leg_order_and_provenance()
    test_retry_semantics()
    test_fx_and_futures_skip_fallback_legs()
    test_attrs_survive_cache_and_dedupe()
    test_ingest_units_dividends_and_serve()
    test_stale_staged_rejected()
    test_parse_variants_and_session_dates()
    test_openbb_bridge()
    test_dividend_adjust_ohlc()
    test_yf_leg_rebuilds_london_only()
    test_chart_leg_rebuilds_london_only()
    test_history_shim_passes_start_and_end_through()
    test_history_shim_fallback_serves_the_dated_window()
    test_history_shim_fallback_keeps_splits_and_raw_closes()
    test_london_leg_on_the_shim_fallback_adjusts_once()
    test_london_cache_key_versioned()
    test_repair_pence_flips()
    test_fx_pair_close_on_its_session()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
