"""Stage IBKR connector price history as the fallback leg of common.yf_history.

Python never talks to the broker. When Yahoo cannot price a symbol, yf_history records it; the
CIO then makes the read-only connector calls this tool prints (`search_contracts`, then
`get_price_history`, both on config/ibkr_allowlist.json `allowed`), saves each response to a
scratch file, and ingests it here. The bars land in the user cache dir (outside the repo), in
Yahoo units, dividend-adjusted the way yfinance's auto_adjust is and, when a dividend was applied, also
as they traded (`traded_bars`, for common.traded_history). yf_history serves them with
df.attrs["price_source"] == "ibkr_staged" until they are older than IC_IBKR_STAGED_MAX_AGE_DAYS.

Connector response (checked live 2026-11-25): parallel arrays `time` (ISO UTC, the session open),
`open`, `high`, `low`, `close`, `volume`, plus `corp_actions` when include_corporate_actions=true.
IBKR uses major units; ingestion scales to pence only for bars staged in pence.

CLI:
  python ibkr_prices.py need
  python ibkr_prices.py ingest GSK.L <response.json> --contract-id 574757089 [--yahoo-units GBp|GBP] [--ref-price 1920]
  python ibkr_prices.py list
  python ibkr_prices.py clear [SYMBOL]
"""
import json
import os
import sys
import tempfile

import pandas as pd

from common import (IBKR_YAHOO, ibkr_prices_dir, ibkr_prices_file, jprint, main_guard, rnd,
                    venue_suffix, _no_price_fallback)

SOURCE = "ibkr_connector:get_price_history"
# Yahoo suffix -> (IBKR exchange to pick in search_contracts, country_code)
EXCHANGE_HINT = {
    "L": ("LSE", "GB"), "AS": ("AEB", "NL"), "DE": ("IBIS", "DE"), "PA": ("SBF", "FR"),
    "MI": ("BVME", "IT"), "HK": ("SEHK", "HK"), "T": ("TSEJ", "JP"), "AX": ("ASX", "AU"),
    "KS": ("KSE", "KR"), "CO": ("CPH", "DK"), "TO": ("TSE", "CA"), "SW": ("EBS", "CH"),
}
# Session date = exchange-local date of the bar's open. Exchanges whose open falls on the previous
# UTC day need their own zone; for the rest the UTC date is the session date.
_SESSION_TZ = {"AX": "Australia/Sydney", "NZ": "Pacific/Auckland", "T": "Asia/Tokyo",
               "KS": "Asia/Seoul", "HK": "Asia/Hong_Kong", "SS": "Asia/Shanghai",
               "SZ": "Asia/Shanghai", "TW": "Asia/Taipei", "SI": "Asia/Singapore"}
_MINOR_UNITS = {"GBP": "GBp"}   # IBKR major-unit currency -> Yahoo minor-unit label for .L lines
NEEDED = "_needed.json"


def ibkr_symbol(yahoo):
    """Yahoo symbol -> the IBKR symbol to search for."""
    for k, v in IBKR_YAHOO.items():
        if v == yahoo and not k.endswith("."):
            return k
    root = str(yahoo).rsplit(".", 1)[0] if venue_suffix(yahoo) else str(yahoo)
    return root.replace("-", " ")


def connector_calls(yahoo, periods=("2y",)):
    suf = venue_suffix(yahoo)
    exch, cc = EXCHANGE_HINT.get(suf, ("US primary listing (NYSE/NASDAQ/ARCA)", "US") if not suf else (None, None))
    long_hist = any(p in ("10y", "max") for p in periods)
    return {
        "symbol": yahoo,
        "1_search_contracts": {"query": ibkr_symbol(yahoo),
                               "pick": f"row with exact symbol, exchange {exch}, country_code {cc}"
                               if exch else "the primary-listing row (check description and country_code)"},
        "2_get_price_history": {"contract_id": "<underlying_contract_id from step 1>", "security_type": "STK",
                                "exchange": exch if exch and "US" not in exch else "omit (SMART)",
                                "step": "ONE_DAY", "period": "FIVE_YEARS", "outside_rth": False,
                                "include_corporate_actions": True},
        "3_save_and_ingest": f"save the response JSON to a scratch file, then: python3 tools/ibkr_prices.py "
                             f"ingest {yahoo} <file> --contract-id <id>"
                             + (" --yahoo-units GBp (or GBP for a GBP-quoted line)" if suf == "L" else ""),
        "note": ("a 10y/max request gets at most 5 years from the connector; the frame's "
                 "attrs['coverage_start'] says so") if long_hist else None,
    }


def parse_response(js, yahoo=None):
    """Connector JSON -> (DataFrame[Open, High, Low, Close, Volume] by session date, corp_actions)."""
    if isinstance(js, dict) and isinstance(js.get("time"), list):
        n = len(js["time"])
        cols = {c: js.get(c) or [None] * n for c in ("open", "high", "low", "close", "volume")}
        raw = pd.DataFrame({"time": js["time"], **cols})
        acts = js.get("corp_actions") or []
    else:
        bars = js.get("bars") if isinstance(js, dict) else js
        if not isinstance(bars, list) or not bars:
            raise ValueError("unrecognised connector response: expected parallel `time` arrays or a bar list")
        pick = {"time": ("time", "t", "date", "datetime"), "open": ("open", "o"), "high": ("high", "h"),
                "low": ("low", "l"), "close": ("close", "c"), "volume": ("volume", "v")}
        raw = pd.DataFrame([{k: next((b.get(a) for a in al if a in b), None) for k, al in pick.items()}
                            for b in bars])
        acts = (js.get("corp_actions") if isinstance(js, dict) else None) or []
    ts = pd.to_datetime(raw.pop("time"), utc=True, errors="coerce")
    tz = _SESSION_TZ.get(venue_suffix(yahoo) if yahoo else "")
    dates = (ts.dt.tz_convert(tz) if tz else ts).dt.tz_localize(None).dt.normalize()
    df = raw.apply(pd.to_numeric, errors="coerce")
    df.index = pd.DatetimeIndex(dates)
    df = df[~df.index.isna()].dropna(subset=["close"])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df.columns = [c.capitalize() for c in df.columns]
    if df.empty:
        raise ValueError("connector response has no bars")
    return df, acts


def dividend_adjust(df, corp_actions):
    """Back-adjust OHLC for cash dividends like yfinance auto_adjust: every bar before an ex-date
    is scaled by (1 - dividend / close on the session before the ex-date). Returns (df, applied, skipped)."""
    out = df.copy()
    applied, skipped = [], []
    factor = pd.Series(1.0, index=out.index)
    for a in corp_actions or []:
        if str(a.get("type", "")).lower() != "cashdividends":
            skipped.append(a)
            continue
        try:
            ex = pd.Timestamp(str(a["date"]))
            div = float(a["value"])
        except (KeyError, TypeError, ValueError):
            skipped.append(a)
            continue
        prior = out[out.index < ex]
        if prior.empty or div <= 0:
            skipped.append(a)
            continue
        prev_close = float(prior["Close"].iloc[-1])
        f = 1.0 - div / prev_close
        if not 0 < f < 1:
            skipped.append(a)
            continue
        factor[factor.index < ex] *= f
        applied.append({"ex_date": str(ex.date()), "dividend": div, "currency": a.get("currency"),
                        "factor": rnd(f, 6)})
    for c in ("Open", "High", "Low", "Close"):
        out[c] = out[c] * factor
    return out, applied, skipped


def choose_scale(yahoo, last_close, yahoo_units=None, ref_price=None):
    """Multiplier from IBKR's major-unit prices to Yahoo's units for this symbol."""
    if yahoo_units:
        return 100.0 if yahoo_units in ("GBp", "GBX", "minor", "pence") else 1.0
    if ref_price:
        r = float(ref_price)
        return min((1.0, 100.0), key=lambda k: abs(last_close * k / r - 1))
    if venue_suffix(yahoo) == "L":
        raise ValueError("a .L symbol needs --yahoo-units GBp|GBP|USD|EUR or --ref-price (IBKR quotes LSE "
                         "shares in pounds; most Yahoo .L lines quote in pence)")
    return 1.0


def _atomic_write(path, obj):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1)
    os.replace(tmp, path)


def ingest(yahoo, response, contract_id=None, yahoo_units=None, ref_price=None, now=None):
    """Normalise a saved connector response and stage it for yf_history. `response` is a path or a dict."""
    if _no_price_fallback(yahoo):
        raise ValueError(f"{yahoo}: FX, futures and deferred-contract symbols are not staged "
                         "(fx_data has its own FRED fallback)")
    js = response
    if isinstance(response, str):
        with open(response, encoding="utf-8") as fh:
            js = json.load(fh)
    df, acts = parse_response(js, yahoo)
    adj, applied, skipped = dividend_adjust(df, acts)
    scale = choose_scale(yahoo, float(df["Close"].iloc[-1]), yahoo_units, ref_price)
    # A 1x scale does not distinguish a pound, dollar or euro line.
    quote_units = "GBp" if scale == 100 else yahoo_units or (js.get("currency") if isinstance(js, dict) else None)
    for c in ("Open", "High", "Low", "Close"):
        adj[c] = adj[c] * scale
        df[c] = df[c] * scale

    def rows(frame):
        return [{"date": str(d.date()), "open": rnd(r.Open, 6), "high": rnd(r.High, 6), "low": rnd(r.Low, 6),
                 "close": rnd(r.Close, 6), "volume": None if pd.isna(r.Volume) else float(r.Volume)}
                for d, r in frame.iterrows()]
    rec = {
        "symbol": yahoo, "contract_id": contract_id, "source": SOURCE,
        "pulled_utc": (now or pd.Timestamp.now(tz="UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "connector_source": js.get("source") if isinstance(js, dict) else None,
        "delayed_s": js.get("delayed") if isinstance(js, dict) else None,
        "units_scale": scale, "quote_units": quote_units,
        "adjusted": "dividends back-adjusted from corp_actions" if applied else "unadjusted (no cash dividends in response)",
        "dividends_applied": applied, "corp_actions_not_applied": skipped,
        "bars": rows(adj), **({"traded_bars": rows(df)} if applied else {}),
    }
    path = ibkr_prices_file(yahoo)
    _atomic_write(path, rec)
    _drop_needed(yahoo)
    return {"symbol": yahoo, "staged": path, "bars": len(rec["bars"]), "first": rec["bars"][0]["date"],
            "last": rec["bars"][-1]["date"], "last_close_yahoo_units": rec["bars"][-1]["close"],
            "units_scale": scale, "dividends_applied": len(applied),
            "note": "yf_history serves these bars only when the Yahoo legs fail"}


def _needed_path():
    return os.path.join(ibkr_prices_dir(), NEEDED)


def _load_needed():
    try:
        with open(_needed_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _drop_needed(yahoo):
    rec = _load_needed()
    if yahoo in rec:
        rec.pop(yahoo)
        _atomic_write(_needed_path(), rec)


def need():
    rec = _load_needed()
    staged = {s["symbol"]: s for s in list_staged()["staged"]}
    out = []
    for sym, ent in sorted(rec.items()):
        st = staged.get(sym)
        out.append({**connector_calls(sym, ent.get("periods") or ["2y"]),
                    "failed_periods": ent.get("periods"), "last_failed_utc": ent.get("last_failed_utc"),
                    "already_staged": bool(st and not st["stale"])})
    return {"needed": out, "count": len(out),
            "policy": "read-only connector calls only (config/ibkr_allowlist.json `allowed`); "
                      "save responses to scratch, never to the run root"}


def list_staged():
    out = []
    max_age = float(os.environ.get("IC_IBKR_STAGED_MAX_AGE_DAYS", "4"))
    today = pd.Timestamp.today().normalize()
    for f in sorted(os.listdir(ibkr_prices_dir())):
        if not f.endswith(".json") or f == NEEDED:
            continue
        try:
            with open(os.path.join(ibkr_prices_dir(), f), encoding="utf-8") as fh:
                rec = json.load(fh)
            bars = rec.get("bars") or []
            last = bars[-1]["date"] if bars else None
            out.append({"symbol": rec.get("symbol"), "bars": len(bars), "first": bars[0]["date"] if bars else None,
                        "last": last, "pulled_utc": rec.get("pulled_utc"), "units_scale": rec.get("units_scale"),
                        "stale": last is None or (today - pd.Timestamp(last)).days > max_age})
        except Exception as e:
            out.append({"file": f, "error": str(e)})
    return {"dir": ibkr_prices_dir(), "staged": out}


def clear(symbol=None):
    removed = []
    for f in os.listdir(ibkr_prices_dir()):
        if not f.endswith(".json"):
            continue
        if symbol is None or f == os.path.basename(ibkr_prices_file(symbol)):
            os.remove(os.path.join(ibkr_prices_dir(), f))
            removed.append(f)
    return {"removed": removed}


def _opt(args, flag):
    return args[args.index(flag) + 1] if flag in args else None


def main():
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd == "need":
        jprint(need())
    elif cmd == "ingest":
        cid = _opt(args, "--contract-id")
        jprint(ingest(args[0], args[1], contract_id=int(cid) if cid else None,
                      yahoo_units=_opt(args, "--yahoo-units"), ref_price=_opt(args, "--ref-price")))
    elif cmd == "list":
        jprint(list_staged())
    elif cmd == "clear":
        jprint(clear(args[0] if args else None))
    else:
        raise ValueError(f"unknown command {cmd!r}; use need | ingest | list | clear")


if __name__ == "__main__":
    main_guard(main)
