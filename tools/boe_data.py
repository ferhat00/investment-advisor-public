"""Bank of England Interactive Statistical Database (IADB): keyless CSV.

Bank Rate, SONIA and the gilt nominal par-yield curve, straight from the source (FRED only
carries OECD monthly averages for the UK). The CSV endpoint is the one the IADB website's own
"download CSV" button calls; it is undocumented, so every output names its URL.

CLI:
  python boe_data.py series IUDBEDR [IUDSOIA ...] [--start 2020-01-01]
  python boe_data.py pack
"""
import io
import sys
import urllib.parse

import pandas as pd

from common import http_get, jprint, main_guard, rnd

URL = "https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp"
SOURCE = "Bank of England IADB"

# key -> (series code, label). Codes checked live 2026-11-25.
SERIES = {
    "bank_rate": ("IUDBEDR", "Official Bank Rate, %"),
    "sonia": ("IUDSOIA", "SONIA overnight rate, %"),
    "gilt_5y": ("IUDSNPY", "5-year gilt nominal par yield, %"),
    "gilt_10y": ("IUDMNPY", "10-year gilt nominal par yield, %"),
    "gilt_20y": ("IUDLNPY", "20-year gilt nominal par yield, %"),
}
_TTL = 6 * 3600
_PACK_START = "2015-01-01"   # fixed so the cache key (the URL) is stable day to day


def series_url(codes, start=_PACK_START):
    q = urllib.parse.urlencode({
        "csv.x": "yes", "Datefrom": pd.Timestamp(start).strftime("%d/%b/%Y"), "Dateto": "now",
        "SeriesCodes": ",".join(codes), "CSVF": "TN", "UsingCodes": "Y", "VPD": "Y", "VFD": "N"})
    return f"{URL}?{q}"


def parse_csv(raw):
    """IADB CSV bytes -> DataFrame indexed by date, one numeric column per series code."""
    text = raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else str(raw)
    if not text.lstrip().upper().startswith("DATE"):
        raise ValueError(f"IADB did not return CSV (starts {text[:60]!r})")
    df = pd.read_csv(io.StringIO(text))
    df["DATE"] = pd.to_datetime(df["DATE"], format="%d %b %Y", errors="coerce")
    df = df.dropna(subset=["DATE"]).set_index("DATE").sort_index()
    return df.apply(pd.to_numeric, errors="coerce")


def series(codes, start=_PACK_START, fetch=None):
    """DataFrame of the requested IADB series codes (daily or monthly, as published)."""
    fetch = fetch or (lambda url: http_get(url, "boe", ttl=_TTL))
    df = parse_csv(fetch(series_url(list(codes), start)))
    missing = [c for c in codes if c not in df.columns]
    if missing:
        raise ValueError(f"IADB returned no column for {missing}")
    return df


def _point(s, label, code, url):
    s = s.dropna()
    if s.empty:
        return {"value": None, "date": None, "label": label, "code": code,
                "source": SOURCE, "source_url": url, "status": "n/a (no observations)"}
    last_d = s.index[-1]
    yr = s[s.index <= last_d - pd.DateOffset(years=1)]
    return {"value": rnd(s.iloc[-1], 4), "date": str(last_d.date()), "label": label, "code": code,
            "chg_1y_pp": rnd(s.iloc[-1] - yr.iloc[-1], 3) if len(yr) else None,
            "source": SOURCE, "source_url": url}


def pack(fetch=None):
    """Latest value, date and 1-year change for every series in SERIES."""
    codes = [c for c, _ in SERIES.values()]
    url = series_url(codes)
    df = series(codes, fetch=fetch)
    out = {key: _point(df[code], label, code, url) for key, (code, label) in SERIES.items()}
    g5, g10 = out["gilt_5y"]["value"], out["gilt_10y"]["value"]
    br = out["bank_rate"]["value"]
    out["derived"] = {
        "curve_10y_minus_bank_rate_pp": rnd(g10 - br, 3) if None not in (g10, br) else None,
        "curve_10y_minus_5y_pp": rnd(g10 - g5, 3) if None not in (g10, g5) else None,
    }
    return out


def main():
    cmd = sys.argv[1]
    if cmd == "series":
        args = sys.argv[2:]
        start = _PACK_START
        if "--start" in args:
            i = args.index("--start")
            start = args[i + 1]
            args = args[:i] + args[i + 2:]
        if not args:
            raise ValueError("usage: boe_data.py series CODE [CODE ...] [--start YYYY-MM-DD]")
        df = series(args, start=start)
        jprint({"source": SOURCE, "source_url": series_url(args, start),
                "series": {c: _point(df[c], c, c, series_url(args, start)) for c in args}})
    elif cmd == "pack":
        jprint(pack())
    else:
        raise ValueError(f"unknown command {cmd!r}; use series | pack")


if __name__ == "__main__":
    main_guard(main)
