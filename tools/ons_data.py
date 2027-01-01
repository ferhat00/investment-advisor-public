"""Office for National Statistics time series: keyless JSON.

ONS is retiring its v0 API. A series' data lives at the website path `<uri>/data`, where the
topic URI is resolved from the CDID through the beta search API (cached a week).

CLI:
  python ons_data.py series D7G7 MM23
  python ons_data.py pack
"""
import sys
import urllib.parse

import pandas as pd

from common import http_json, jprint, main_guard, rnd

SEARCH = "https://api.beta.ons.gov.uk/v1/search?"
WEB = "https://www.ons.gov.uk{uri}/data"
SOURCE = "ONS"

# key -> (CDID, dataset, label, kind). kind "rate" = already a % rate; "index" = level.
SERIES = {
    "cpi_yoy": ("D7G7", "MM23", "CPI annual rate, %", "rate"),
    "cpih_yoy": ("L55O", "MM23", "CPIH annual rate, %", "rate"),
    "core_cpi_yoy": ("DKO8", "MM23", "CPI ex energy, food, alcohol & tobacco, annual rate, %", "rate"),
    "unemployment_rate": ("MGSX", "LMS", "Unemployment rate 16+, SA, %", "rate"),
    "regular_pay_growth": ("KAI9", "LMS", "AWE regular pay, 3m avg y/y, %", "rate"),
    "gva_monthly_index": ("ECY2", "MGDP", "Monthly GVA index, CVM SA", "index"),
}
_TTL = 12 * 3600
_URI_TTL = 7 * 86400


def resolve_uri(cdid, dataset, fetch=None):
    """CDID + dataset -> website topic URI, via the beta search API."""
    fetch = fetch or (lambda url: http_json(url, "ons-uri", ttl=_URI_TTL))
    url = SEARCH + urllib.parse.urlencode({"content_type": "timeseries", "cdids": cdid.upper()})
    items = (fetch(url) or {}).get("items") or []
    ds = dataset.upper()
    for it in items:
        if str(it.get("dataset_id", "")).upper() == ds and it.get("uri"):
            return it["uri"]
    for it in items:
        if it.get("uri") and f"/{dataset.lower()}" in it["uri"]:
            return it["uri"]
    raise ValueError(f"ONS search found no {cdid}/{dataset} series")


def _parse_date(s):
    s = str(s).strip()
    if " Q" in s:
        return pd.Period(s.replace(" ", ""), freq="Q").to_timestamp()
    for fmt in ("%Y %b", "%Y"):
        try:
            return pd.to_datetime(s, format=fmt)
        except ValueError:
            continue
    return pd.NaT


def parse_series(js, freq=None):
    """ONS timeseries JSON -> (Series, title, frequency). Prefers months, then quarters, then years."""
    order = [freq] if freq else ["months", "quarters", "years"]
    for f in order:
        rows = js.get(f) or []
        if rows:
            idx = [_parse_date(r.get("date")) for r in rows]
            vals = pd.to_numeric([r.get("value") for r in rows], errors="coerce")
            s = pd.Series(vals, index=pd.DatetimeIndex(idx)).dropna()
            s = s[~s.index.isna()].sort_index()
            title = (js.get("description") or {}).get("title")
            return s, title, f
    raise ValueError("ONS response has no months/quarters/years data")


def series(cdid, dataset, fetch=None, uri_fetch=None, freq=None):
    """(Series, meta) for one CDID."""
    uri = resolve_uri(cdid, dataset, fetch=uri_fetch)
    url = WEB.format(uri=uri)
    fetch = fetch or (lambda u: http_json(u, "ons", ttl=_TTL))
    s, title, f = parse_series(fetch(url), freq=freq)
    return s, {"cdid": cdid.upper(), "dataset": dataset.upper(), "title": title,
               "frequency": f, "source_url": url}


def _point(s, meta, label, kind):
    if s.empty:
        return {"value": None, "date": None, "label": label, "source": SOURCE, **meta,
                "status": "n/a (no observations)"}
    out = {"value": rnd(s.iloc[-1], 3), "date": str(s.index[-1].date()), "label": label,
           "source": SOURCE, **meta}
    if len(s) > 1:
        out["prior"] = rnd(s.iloc[-2], 3)
    if kind == "index" and len(s) > 1:
        out["mom_pct"] = rnd(100 * (s.iloc[-1] / s.iloc[-2] - 1), 2)
        if len(s) > 13:
            out["yoy_pct"] = rnd(100 * (s.iloc[-1] / s.iloc[-13] - 1), 2)
    return out


def pack(fetch=None, uri_fetch=None):
    """Latest observation for every series in SERIES; a failed series becomes an error entry."""
    out, errors = {}, []
    for key, (cdid, ds, label, kind) in SERIES.items():
        try:
            s, meta = series(cdid, ds, fetch=fetch, uri_fetch=uri_fetch)
            out[key] = _point(s, meta, label, kind)
        except Exception as e:
            errors.append(f"{key} ({cdid}/{ds}): {e}")
            out[key] = {"value": None, "label": label, "source": SOURCE,
                        "status": "n/a (fetch failed — see errors)"}
    out["errors"] = errors
    return out


def main():
    cmd = sys.argv[1]
    if cmd == "series":
        cdid, ds = sys.argv[2], sys.argv[3]
        s, meta = series(cdid, ds)
        jprint({**_point(s, meta, meta.get("title") or cdid, "rate"),
                "last_12": [[str(d.date()), rnd(v, 3)] for d, v in s.tail(12).items()]})
    elif cmd == "pack":
        jprint(pack())
    else:
        raise ValueError(f"unknown command {cmd!r}; use series | pack")


if __name__ == "__main__":
    main_guard(main)
