"""European Central Bank Data Portal: keyless SDMX REST, CSV format.

Policy rates, €STR, the euro-area AAA yield curve, HICP inflation and reference FX rates.

CLI:
  python ecb_data.py series FM D.U2.EUR.4F.KR.DFR.LEV [--start 2020-01-01]
  python ecb_data.py pack
"""
import io
import sys

import pandas as pd

from common import http_get, jprint, main_guard, rnd

BASE = "https://data-api.ecb.europa.eu/service/data/{flow}/{key}?format=csvdata&detail=dataonly&startPeriod={start}"
SOURCE = "ECB Data Portal"

# key -> (flow, series key, label). Checked live 2026-11-25. HICP moved from the `ICP` flow
# (frozen at 2025-12) to `HICP` with provider code 4D0.
SERIES = {
    "deposit_rate": ("FM", "D.U2.EUR.4F.KR.DFR.LEV", "ECB deposit facility rate, %"),
    "estr": ("EST", "B.EU000A2X2A25.WT", "€STR, %"),
    "ea_aaa_10y": ("YC", "B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y", "Euro-area AAA 10y spot yield, %"),
    "hicp_yoy": ("HICP", "M.U2.N.000000.4D0.ANR", "Euro-area HICP, annual rate, %"),
    "core_hicp_yoy": ("HICP", "M.U2.N.XEF000.4D0.ANR", "Euro-area HICP ex energy & food, annual rate, %"),
    "eurgbp": ("EXR", "D.GBP.EUR.SP00.A", "EUR/GBP ECB reference rate"),
    "eurusd": ("EXR", "D.USD.EUR.SP00.A", "EUR/USD ECB reference rate"),
}
_TTL = 6 * 3600
_PACK_START = "2015-01-01"


def series_url(flow, key, start=_PACK_START):
    return BASE.format(flow=flow, key=key, start=start)


def _parse_period(p):
    p = str(p)
    if "-Q" in p:
        return pd.Period(p.replace("-", ""), freq="Q").to_timestamp()
    return pd.to_datetime(p, errors="coerce")


def parse_csv(raw):
    """ECB csvdata bytes -> Series of OBS_VALUE indexed by TIME_PERIOD."""
    text = raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else str(raw)
    if not text.startswith("KEY"):
        raise ValueError(f"ECB did not return CSV (starts {text[:80]!r})")
    df = pd.read_csv(io.StringIO(text))
    idx = pd.DatetimeIndex([_parse_period(p) for p in df["TIME_PERIOD"]])
    s = pd.Series(pd.to_numeric(df["OBS_VALUE"], errors="coerce").values, index=idx)
    return s[~s.index.isna()].dropna().sort_index()


def series(flow, key, start=_PACK_START, fetch=None):
    fetch = fetch or (lambda url: http_get(url, "ecb", ttl=_TTL))
    return parse_csv(fetch(series_url(flow, key, start)))


def _point(s, label, flow, key):
    url = series_url(flow, key)
    if s.empty:
        return {"value": None, "date": None, "label": label, "source": SOURCE, "source_url": url,
                "status": "n/a (no observations)"}
    last_d = s.index[-1]
    yr = s[s.index <= last_d - pd.DateOffset(years=1)]
    return {"value": rnd(s.iloc[-1], 4), "date": str(last_d.date()), "label": label,
            "chg_1y": rnd(s.iloc[-1] - yr.iloc[-1], 4) if len(yr) else None,
            "series": f"{flow}/{key}", "source": SOURCE, "source_url": url}


def pack(fetch=None):
    """Latest value, date and 1-year change for every series in SERIES."""
    out, errors = {}, []
    for name, (flow, key, label) in SERIES.items():
        try:
            out[name] = _point(series(flow, key, fetch=fetch), label, flow, key)
        except Exception as e:
            errors.append(f"{name} ({flow}/{key}): {e}")
            out[name] = {"value": None, "label": label, "source": SOURCE,
                         "status": "n/a (fetch failed — see errors)"}
    out["errors"] = errors
    return out


def main():
    cmd = sys.argv[1]
    if cmd == "series":
        flow, key = sys.argv[2], sys.argv[3]
        start = sys.argv[sys.argv.index("--start") + 1] if "--start" in sys.argv else _PACK_START
        s = series(flow, key, start=start)
        jprint({**_point(s, f"{flow}/{key}", flow, key),
                "last_12": [[str(d.date()), rnd(v, 4)] for d, v in s.tail(12).items()]})
    elif cmd == "pack":
        jprint(pack())
    else:
        raise ValueError(f"unknown command {cmd!r}; use series | pack")


if __name__ == "__main__":
    main_guard(main)
